"""Filtrage d'une demande et restauration d'une réponse au format OpenAI (`chat/completions`).

Rien ici ne parle au réseau : ce module transforme des dictionnaires. Le serveur est dans `serveur.py`.
"""

import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

import regex

from celodata import journal
from celodata.detection.base import Detecteur, Detection
from celodata.detection.fusion import DetecteurCompose
from celodata.detection.regles import DetecteurRegles
from celodata.moteur import Restauration, analyser, pseudonymiser, restaurer, texte_motif_jetons
from celodata.prereglages import ORIGINE
from celodata.table import Table

TEXTES_GARDES = 2000
# Un jeton coupé entre deux morceaux d'une réponse en flux tient largement dans cette longueur.
LONGUEUR_RETENUE = 80
# Un nombre JSON plus court (quantité, limite, page) n'est pas filtré : il ne désigne personne à lui seul.
CHIFFRES_MIN_NOMBRE = 5
# Début de ligne gardé pendant un flux, pour savoir si un jeton est dans une adresse.
LIGNE_GARDEE = 20_000

# Champs retirés : ils peuvent identifier la personne ou répéter le document, et la réponse s'en passe.
CHAMPS_RETIRES = frozenset({"user", "metadata", "safety_identifier", "prompt_cache_key", "prediction"})
# Réglages dont le texte est un nom de modèle ou une option, jamais le contenu d'un document.
CHAMPS_OPTIONS = frozenset({
    "model", "models", "provider", "tool_choice", "function_call", "reasoning_effort", "reasoning", "thinking",
    "verbosity", "service_tier", "modalities", "stream_options", "logit_bias",
})  # fmt: skip
# Définitions écrites par un développeur : filtrées sans le modèle d'entités, qui les abîmerait.
CHAMPS_DEFINITIONS = frozenset({"tools", "functions", "response_format", "stop"})
# Dans une définition, ces clés portent des noms techniques dont dépend l'appel...
CLES_TECHNIQUES = frozenset({"name", "type", "required", "$ref", "$schema", "$id", "format", "pattern"})
# ... sauf sous celles-ci, qui contiennent des données d'exemple.
CLES_DONNEES = frozenset({"default", "example", "examples", "enum", "const"})
TEXTES_MESSAGE = ("refusal", "reasoning_content", "reasoning")


class DemandeRefusee(Exception):
    """La demande contient quelque chose que la passerelle ne sait pas filtrer. Elle n'est pas transmise."""


class Session:
    """Ce que la passerelle garde en mémoire pour un utilisateur : sa table ouverte et les textes déjà filtrés."""

    def __init__(self, table: Table) -> None:
        self.table = table
        # Verrou propre à cet utilisateur : ses accès table / streaming ne bloquent pas les autres.
        self.verrou = threading.Lock()
        self.derniere_activite = time.monotonic()
        # Une discussion renvoie tout son historique à chaque message : on ne le réanalyse pas.
        # Seuls l'empreinte du texte et son résultat filtré sont gardés.
        self.deja: OrderedDict[bytes, str] = OrderedDict()


def _dans_json(texte: str, transformer: Callable[[str], str], cles: Callable[[str], str] | None = None) -> str:
    """Applique `transformer` aux chaînes et aux grands nombres d'un texte JSON, en gardant un JSON valide.

    `cles` s'applique aux noms des champs (`transformer` par défaut). Un nombre à masquer (carte, SIRET...) devient une chaîne : son jeton. Les autres restent des nombres.
    """
    try:
        donnees = json.loads(texte)
    except ValueError:
        return transformer(texte)

    def parcourir(v):
        if isinstance(v, str):
            return transformer(v)
        if isinstance(v, (int, float)) and sum(c.isdigit() for c in str(v)) >= CHIFFRES_MIN_NOMBRE:
            filtre = transformer(str(v))
            return v if filtre == str(v) else filtre
        if isinstance(v, list):
            return [parcourir(x) for x in v]
        if isinstance(v, dict):
            return {(cles or transformer)(k): parcourir(x) for k, x in v.items()}
        return v

    return json.dumps(parcourir(donnees), ensure_ascii=False)


# ---------- demande ----------


def _filtrer_texte(texte: str, session: Session, detecteur: Detecteur, nouvelles: list[Detection]) -> str:
    if not texte.strip():
        return texte
    cle = hashlib.sha256(texte.encode("utf-8")).digest()
    if cle in session.deja:
        session.deja.move_to_end(cle)
        return session.deja[cle]
    detections = analyser(texte, detecteur, session.table)
    filtre = pseudonymiser(texte, detections, session.table).texte
    nouvelles.extend(detections)
    session.deja[cle] = filtre
    if len(session.deja) > TEXTES_GARDES:
        session.deja.popitem(last=False)
    return filtre


_detecteur_definitions: DetecteurCompose | None = None


def _filtrer_definition(texte: str, table: Table, nouvelles: list[Detection]) -> str:
    """Filtre un texte technique : les règles et les valeurs déjà connues, sans le modèle d'entités."""
    global _detecteur_definitions
    if _detecteur_definitions is None:
        _detecteur_definitions = DetecteurCompose("regles", [DetecteurRegles()])
    detections = analyser(texte, _detecteur_definitions, table, frozenset(ORIGINE["Informatique"]))
    nouvelles.extend(detections)
    return pseudonymiser(texte, detections, table).texte if detections else texte


def _parcourir_definition(v, filtrer: Callable[[str], str], dans: str = ""):
    """`dans` vaut "properties" (les clés sont des noms de champs), "donnees" (exemples) ou rien."""
    if isinstance(v, str):
        return filtrer(v)
    if isinstance(v, list):
        return [_parcourir_definition(x, filtrer, dans) for x in v]
    if not isinstance(v, dict):
        return v
    sortie = {}
    for k, x in v.items():
        if dans == "donnees":
            suite = "donnees"
        elif dans == "properties":
            suite = ""
        elif k in CLES_TECHNIQUES and not isinstance(x, dict):
            sortie[k] = x
            continue
        else:
            suite = "donnees" if k in CLES_DONNEES else "properties" if k == "properties" else ""
        sortie[k] = _parcourir_definition(x, filtrer, suite)
    return sortie


def _contient_du_texte(v) -> bool:
    if isinstance(v, dict):
        return any(_contient_du_texte(x) for x in v.values())
    if isinstance(v, list):
        return any(_contient_du_texte(x) for x in v)
    return isinstance(v, str)


def _filtrer_fonction(fonction, filtrer: Callable[[str], str], cles: Callable[[str], str]) -> dict:
    if not isinstance(fonction, dict) or not isinstance(fonction.get("arguments") or "", str):
        raise DemandeRefusee("Appel d'outil mal formé.")
    sortie = {k: fonction[k] for k in ("name", "arguments") if k in fonction}
    if sortie.get("arguments"):
        sortie["arguments"] = _dans_json(sortie["arguments"], filtrer, cles)
    return sortie


def _filtrer_appel(appel, filtrer: Callable[[str], str], cles: Callable[[str], str]) -> dict:
    if not isinstance(appel, dict):
        raise DemandeRefusee("Appel d'outil mal formé.")
    sortie = {k: appel[k] for k in ("id", "type", "index") if k in appel}
    if "function" in appel:
        sortie["function"] = _filtrer_fonction(appel["function"], filtrer, cles)
    elif isinstance(appel.get("custom"), dict) and isinstance(appel["custom"].get("input"), str):
        sortie["custom"] = {"name": appel["custom"].get("name"), "input": filtrer(appel["custom"]["input"])}
    else:
        raise DemandeRefusee("Type d'appel d'outil non pris en charge.")
    # Gemini refuse un appel d'outil renvoyé sans sa signature, qui est illisible et vient de lui.
    supplement = appel.get("extra_content")
    google = supplement.get("google") if isinstance(supplement, dict) else None
    if isinstance(google, dict) and isinstance(google.get("thought_signature"), str):
        sortie["extra_content"] = {"google": {"thought_signature": google["thought_signature"]}}
    return sortie


def filtrer_demande(corps: dict, session: Session, detecteur: Detecteur) -> dict:
    """Rend la demande à transmettre à l'IA : chaque texte est filtré, retiré, ou fait refuser la demande."""
    if not isinstance(corps, dict) or not isinstance(corps.get("messages"), list):
        raise DemandeRefusee("La demande doit contenir une liste « messages ».")
    nouvelles: list[Detection] = []
    filtrer = lambda t: _filtrer_texte(t, session, detecteur, nouvelles)  # noqa: E731

    definition = lambda t: _filtrer_definition(t, session.table, nouvelles)  # noqa: E731

    sortie = {k: v for k, v in corps.items() if k not in CHAMPS_RETIRES}
    connus = CHAMPS_OPTIONS | CHAMPS_DEFINITIONS | {"messages"}
    inconnus = sorted(k for k, v in sortie.items() if k not in connus and _contient_du_texte(v))
    if inconnus:
        raise DemandeRefusee(f"La passerelle ne sait pas filtrer ces champs : {', '.join(inconnus)}.")
    messages = []
    for message in corps["messages"]:
        if not isinstance(message, dict):
            raise DemandeRefusee("Message mal formé.")
        # Un champ inconnu n'est gardé que s'il ne porte aucun texte.
        m = {
            k: v
            for k, v in message.items()
            if k in ("role", "content", "tool_call_id", "tool_calls", "function_call") or not _contient_du_texte(v)
        }
        if m.get("role") in ("tool", "function") and isinstance(message.get("name"), str):
            m["name"] = message["name"]
        for champ in TEXTES_MESSAGE:
            if isinstance(message.get(champ), str):
                m[champ] = filtrer(message[champ])
        contenu = m.get("content")
        if isinstance(contenu, str):
            m["content"] = filtrer(contenu)
        elif isinstance(contenu, list):
            parties = []
            for partie in contenu:
                if not (isinstance(partie, dict) and partie.get("type") == "text" and isinstance(partie.get("text"), str)):
                    raise DemandeRefusee(
                        "La passerelle ne filtre que le texte : les images et les fichiers joints sont refusés."
                    )
                propre = {"type": "text", "text": filtrer(partie["text"])}
                if partie.get("cache_control"):
                    propre["cache_control"] = {"type": "ephemeral"}
                parties.append(propre)
            m["content"] = parties
        elif contenu is not None:
            raise DemandeRefusee("Contenu de message non pris en charge.")
        if m.get("tool_calls"):
            if not isinstance(m["tool_calls"], list):
                raise DemandeRefusee("Appel d'outil mal formé.")
            m["tool_calls"] = [_filtrer_appel(a, filtrer, definition) for a in m["tool_calls"]]
        if m.get("function_call"):
            m["function_call"] = _filtrer_fonction(m["function_call"], filtrer, definition)
        messages.append(m)
    sortie["messages"] = messages
    # Après les messages : une valeur qui vient d'y être trouvée est masquée aussi dans les définitions.
    for champ in sorted(CHAMPS_DEFINITIONS & sortie.keys()):
        sortie[champ] = _parcourir_definition(sortie[champ], definition)
    if nouvelles:
        journal.filtrage(session.table, nouvelles, mode="passerelle", detecteur=detecteur.nom)
    return sortie


# ---------- réponse entière ----------


def _cumuler(bilan: Restauration, r: Restauration) -> str:
    bilan.inconnus += [j for j in r.inconnus if j not in bilan.inconnus]
    bilan.approximatifs += r.approximatifs
    bilan.liens += r.liens
    return r.texte


def restaurer_reponse(corps: dict, session: Session) -> dict:
    """Remet les vraies valeurs dans une réponse non diffusée en flux."""
    bilan = Restauration("")
    rendre = lambda t: _cumuler(bilan, restaurer(t, session.table, proteger_liens=True))  # noqa: E731
    for choix in corps.get("choices") or []:
        message = choix.get("message") or {}
        if isinstance(message.get("content"), str):
            message["content"] = rendre(message["content"])
        for appel in message.get("tool_calls") or []:
            fonction = appel.get("function") or {}
            if isinstance(fonction.get("arguments"), str):
                fonction["arguments"] = _dans_json(fonction["arguments"], rendre)
    journal.restauration(session.table, bilan)
    return corps


# ---------- réponse en flux ----------


class FluxRestaure:
    """Restaure une réponse qui arrive par morceaux.

    Un jeton peut être coupé entre deux morceaux (« PERSON », « NE_1 », « 2 »). La fin d'un morceau
    est donc retenue tant qu'elle peut être le début d'un jeton, et rendue avec le morceau suivant.
    """

    def __init__(self, session: Session) -> None:
        self._table = session.table
        texte = texte_motif_jetons(session.table.types())
        self._motif = regex.compile(texte, regex.IGNORECASE) if texte else None
        self._contenus: dict[int, str] = {}
        # Par réponse : la ligne en cours, telle que l'IA l'a écrite.
        self._lignes: dict[int, str] = {}
        self._arguments: dict[tuple[int, int], str] = {}
        self._enveloppe: dict = {}
        self.bilan = Restauration("")

    def _coupe(self, tampon: str) -> int:
        """Position à partir de laquelle la fin du tampon peut encore devenir un jeton."""
        if self._motif:
            for debut in range(max(0, len(tampon) - LONGUEUR_RETENUE), len(tampon)):
                if self._motif.fullmatch(tampon, debut, partial=True):
                    return debut
        return len(tampon)

    def _rendre(self, texte: str, avant: str = "") -> str:
        if not texte:
            return texte
        return _cumuler(self.bilan, restaurer(texte, self._table, proteger_liens=True, avant=avant))

    def _rendre_contenu(self, i: int, texte: str) -> str:
        avant = self._lignes.get(i, "")
        self._lignes[i] = (avant + texte).rsplit("\n", 1)[-1][-LIGNE_GARDEE:]
        return self._rendre(texte, avant)

    def morceau(self, donnees: dict) -> dict:
        self._enveloppe = {k: v for k, v in donnees.items() if k not in ("choices", "usage")}
        for choix in donnees.get("choices") or []:
            i = choix.get("index", 0)
            delta = choix.get("delta") or {}
            fin = choix.get("finish_reason") is not None
            if isinstance(delta.get("content"), str) or (fin and self._contenus.get(i)):
                tampon = self._contenus.get(i, "") + (delta.get("content") or "")
                coupe = len(tampon) if fin else self._coupe(tampon)
                delta["content"] = self._rendre_contenu(i, tampon[:coupe])
                self._contenus[i] = tampon[coupe:]
            # Les arguments d'un appel d'outil sont rendus d'un bloc à la fin, pour rester un JSON valide.
            for appel in delta.get("tool_calls") or []:
                fonction = appel.get("function") or {}
                if isinstance(fonction.get("arguments"), str):
                    cle = (i, appel.get("index", 0))
                    self._arguments[cle] = self._arguments.get(cle, "") + fonction["arguments"]
                    fonction["arguments"] = ""
            if fin:
                for (j, outil), arguments in sorted(self._arguments.items()):
                    if j == i and arguments:
                        delta.setdefault("tool_calls", []).append(
                            {"index": outil, "function": {"arguments": _dans_json(arguments, self._rendre)}}
                        )
                        self._arguments[(j, outil)] = ""
            choix["delta"] = delta
        return donnees

    def reste(self) -> dict | None:
        """Ce qui est encore retenu quand le flux se termine sans prévenir."""
        choix = [
            {"index": i, "delta": {"content": self._rendre_contenu(i, tampon)}, "finish_reason": None}
            for i, tampon in sorted(self._contenus.items())
            if tampon
        ]
        for (i, outil), arguments in sorted(self._arguments.items()):
            if arguments:
                appel = {"index": outil, "function": {"arguments": _dans_json(arguments, self._rendre)}}
                choix.append({"index": i, "delta": {"tool_calls": [appel]}, "finish_reason": None})
        self._contenus.clear()
        self._arguments.clear()
        return {**self._enveloppe, "choices": choix} if choix else None


def reponse_en_morceau(corps: dict) -> dict:
    """Met une réponse entière, déjà restaurée, sous la forme d'un seul morceau de flux."""
    choix = []
    for c in corps.get("choices") or []:
        delta = dict(c.get("message") or {})
        if delta.get("tool_calls"):
            delta["tool_calls"] = [{"index": i, **a} for i, a in enumerate(delta["tool_calls"])]
        choix.append({"index": c.get("index", 0), "delta": delta, "finish_reason": c.get("finish_reason") or "stop"})
    return {**corps, "object": "chat.completion.chunk", "choices": choix}

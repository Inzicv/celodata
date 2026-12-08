"""Écriture d'un petit fichier important : l'ancien contenu ou le nouveau, jamais un fichier coupé."""

import os
from pathlib import Path


def ecrire(chemin: Path, contenu: bytes) -> None:
    provisoire = chemin.with_name(chemin.name + ".tmp")
    with open(provisoire, "wb") as f:
        f.write(contenu)
        f.flush()
        os.fsync(f.fileno())
    os.replace(provisoire, chemin)

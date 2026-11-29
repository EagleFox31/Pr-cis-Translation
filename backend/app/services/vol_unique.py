"""Un seul calcul pour des demandes identiques et simultanées.

Deux clics, deux onglets, ou un second appareil : sans partage, chaque requête
refaisait le même rendu (285 pages = plusieurs minutes de calcul chacune). Le
premier arrivé calcule ; les suivants attendent son résultat au lieu de relancer
le travail.

Le partage ne dure que le temps du calcul : l'entrée est retirée dès qu'il est
fini, réussi ou non. Un échec n'est donc jamais retenu — l'appel suivant
recalcule. Un appel isolé passe par le même chemin qu'avant (aucune attente).
"""
from __future__ import annotations
import threading
from concurrent.futures import Future
from typing import Callable, Hashable, TypeVar

T = TypeVar("T")

_verrou = threading.Lock()
_en_cours: dict[Hashable, Future] = {}


def partager(cle: Hashable, fabriquer: Callable[[], T]) -> T:
    """Exécute `fabriquer` une seule fois pour toutes les demandes de même `cle`
    simultanées. Les autres appelants reçoivent le même résultat, ou la même
    exception (HTTPException comprise) que le premier.

    Bloquante : à appeler depuis un thread (`run_in_threadpool`), jamais
    directement depuis la boucle d'événements.
    """
    with _verrou:
        futur = _en_cours.get(cle)
        proprietaire = futur is None
        if proprietaire:
            futur = Future()
            _en_cours[cle] = futur
    if not proprietaire:
        return futur.result()

    try:
        resultat = fabriquer()
    except BaseException as exc:
        # Retiré AVANT de réveiller les autres : un appel qui arrive juste
        # après recalcule au lieu de retomber sur l'échec.
        with _verrou:
            _en_cours.pop(cle, None)
        futur.set_exception(exc)
        raise
    with _verrou:
        _en_cours.pop(cle, None)
    futur.set_result(resultat)
    return resultat

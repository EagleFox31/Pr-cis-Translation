"""Exécution unique par clé : des demandes identiques simultanées partagent
un seul calcul.

Deux clics sur « Télécharger » (ou deux onglets) lançaient chacun un rendu
complet du même document : le double de LibreOffice et de mémoire pour un
résultat identique. Ici, la première demande lance la tâche ; les suivantes,
tant qu'elle tourne, attendent la même tâche et reçoivent le même résultat
(ou la même exception). Une fois la tâche finie, la clé est retirée : une
demande ultérieure recalcule (le résultat n'est pas mis en cache ici).

Un demandeur qui se déconnecte n'annule pas la tâche des autres
(`asyncio.shield`).
"""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Hashable


class UneFois:
    def __init__(self) -> None:
        self._en_cours: dict[Hashable, asyncio.Task] = {}

    def en_cours(self) -> int:
        return len(self._en_cours)

    async def executer(self, cle: Hashable,
                       fabrique: Callable[[], Awaitable[Any]]) -> Any:
        tache = self._en_cours.get(cle)
        if tache is None:
            tache = asyncio.ensure_future(fabrique())
            self._en_cours[cle] = tache

            def _retirer(t: asyncio.Task, cle=cle) -> None:
                if self._en_cours.get(cle) is t:
                    del self._en_cours[cle]
                # Exception jamais relue (tous les demandeurs partis) : la
                # marquer lue évite l'avertissement « never retrieved ».
                if not t.cancelled():
                    t.exception()

            tache.add_done_callback(_retirer)
        return await asyncio.shield(tache)


# Téléchargements de traductions (route GET /documents/{id}/download).
telechargements = UneFois()

"""Inscription : la langue de l'interface est enregistrée sur le compte.

Sans elle, toutes les relances (rappels, nouveautés) partaient en français,
même pour un client inscrit depuis la version anglaise du site.
"""
import unittest
from unittest.mock import AsyncMock, patch
import uuid

import test_beta_program as fixtures  # pose JWT_SECRET et les variables d'environnement
from sqlalchemy import select

from app.models import User


class LangueInscriptionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = fixtures.BetaTests()
        await self.fx.asyncSetUp()

    async def asyncTearDown(self):
        await self.fx.asyncTearDown()

    async def inscrire(self, route, entetes, **corps):
        email = f"langue-{uuid.uuid4().hex[:8]}@example.com"
        with patch("app.api.auth.send_verification_email", AsyncMock()):
            r = await self.fx.client.post(route, json={"email": email, **corps},
                headers={"X-API-Key": fixtures.config.FRONTEND_API_KEY, **entetes})
        self.assertIn(r.status_code, (200, 201), r.text)
        async with self.fx.sessions() as db:
            return (await db.execute(select(User.langue).where(User.email == email))).scalar_one()

    async def test_langue_de_l_interface_enregistree(self):
        self.assertEqual(await self.inscrire("/api/auth/register", {"Accept-Language": "en-US,en;q=0.9"}), "en")
        self.assertEqual(await self.inscrire("/api/auth/login", {"Accept-Language": "en"}), "en")
        self.assertEqual(await self.inscrire("/api/auth/register-password", {"Accept-Language": "en"},
                                             password="Un-mot-de-passe-solide-42"), "en")

    async def test_sans_en_tete_ou_langue_inconnue_reste_en_francais(self):
        self.assertEqual(await self.inscrire("/api/auth/register", {}), "fr")
        self.assertEqual(await self.inscrire("/api/auth/register", {"Accept-Language": "xx"}), "fr")


if __name__ == "__main__":
    unittest.main()

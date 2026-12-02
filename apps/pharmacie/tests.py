"""
Tests unitaires et transactionnels du module Gestion de Stock Pharmaceutique & Achats :
- Sortie de stock stricte FEFO (First Expired, First Out)
- Mise en quarantaine / Rappel de lot
- Suggestion automatique de commande : (Stock Max - Stock Actuel) si Stock Actuel <= Seuil d'alerte
- Réception de livraison avec N° de lot + Date de péremption obligatoires et recalcul du PMP
- Inventaire tournant avec justification obligatoire et journal d'audit immuable
"""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.core.excel_utils import build_xlsx_bytes, parse_excel_or_csv_bytes
from apps.core.models import Patient, UserRole
from apps.pharmacie.models import (
    CategorieProduitChoices,
    CommandeAchat,
    Fournisseur,
    LigneCommandeAchat,
    LotStock,
    MouvementStock,
    ProduitPharmaceutique,
    StatutCommandeChoices,
    StatutLotChoices,
)
from apps.pharmacie.services import (
    ajuster_inventaire_tournant,
    creer_commande_achat_depuis_lignes,
    dispensation_sortie_fefo,
    generer_suggestions_reapprovisionnement,
    mettre_lot_en_quarantaine_ou_rappel,
    receptionner_livraison_commande,
)

User = get_user_model()


class PharmacieStockAchatsTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="pharmacien_chef",
            password="StrongPassword123!",
            first_name="Amine",
            last_name="Khelifi",
            role=UserRole.ADMIN,
        )
        self.today = timezone.localdate()

        self.fournisseur = Fournisseur.objects.create(
            nom="Grossiste Test Pharma",
            contact="Service Commandes",
            email="contact@testpharma.dz",
            delai_livraison_moyen=2,
        )

        self.produit = ProduitPharmaceutique.objects.create(
            code_cip_ean13="3400939999991",
            dci="Paracétamol",
            nom_commercial="Paracétamol Hospitalier",
            dosage="1000 mg",
            forme_galenique="Comprimé",
            categorie=CategorieProduitChoices.MEDICAMENT_REMBOURSABLE,
            fournisseur_prefere=self.fournisseur,
            prix_achat_ht=Decimal("10.00"),
            prix_moyen_pondere_ht=Decimal("10.00"),
            taux_tva=Decimal("2.10"),
            stock_minimum=30,
            stock_securite=10,
            stock_maximum=100,
        )

    def test_fefo_strict_order_across_multiple_lots(self) -> None:
        """
        Vérifie que la sortie de stock prélève en priorité sur le lot expirant le plus tôt (FEFO),
        puis complète sur le lot suivant.
        """
        lot_lointain = LotStock.objects.create(
            produit=self.produit,
            numero_lot="LOT-2027-LOIN",
            date_peremption=self.today + timedelta(days=300),
            quantite_disponible=20,
            statut=StatutLotChoices.ACTIF,
        )
        lot_proche = LotStock.objects.create(
            produit=self.produit,
            numero_lot="LOT-2026-PROCHE",
            date_peremption=self.today + timedelta(days=40),
            quantite_disponible=10,
            statut=StatutLotChoices.PROCHE_PEREMPTION,
        )

        # Sortie de 15 unités : doit vider les 10 du lot_proche puis prendre 5 sur lot_lointain
        mouvements = dispensation_sortie_fefo(
            produit_id=self.produit.id,
            quantite_demandee=15,
            utilisateur=self.user,
            motif_reference="Dotation Service Urgences",
        )
        self.assertEqual(len(mouvements), 2)
        lot_proche.refresh_from_db()
        lot_lointain.refresh_from_db()

        self.assertEqual(lot_proche.quantite_disponible, 0)
        self.assertEqual(lot_lointain.quantite_disponible, 15)
        self.assertEqual(self.produit.stock_actuel, 15)

    def test_quarantine_and_suggestion_formula(self) -> None:
        """
        Vérifie la mise en quarantaine d'un lot et le calcul de la suggestion de réapprovisionnement
        selon la formule (Stock Max - Stock Actuel) lorsque Stock Actuel <= Seuil d'alerte.
        """
        lot1 = LotStock.objects.create(
            produit=self.produit,
            numero_lot="LOT-ACTIF-1",
            date_peremption=self.today + timedelta(days=180),
            quantite_disponible=22,  # <= stock_minimum (30)
            statut=StatutLotChoices.ACTIF,
        )
        lot_suspect = LotStock.objects.create(
            produit=self.produit,
            numero_lot="LOT-SUSPECT-2",
            date_peremption=self.today + timedelta(days=180),
            quantite_disponible=50,
            statut=StatutLotChoices.ACTIF,
        )

        # Isoler lot_suspect en QUARANTAINE
        mettre_lot_en_quarantaine_ou_rappel(
            lot_id=lot_suspect.id,
            nouveau_statut=StatutLotChoices.QUARANTAINE,
            motif="Alerte sanitaire ANSM - Lot isolé",
            utilisateur=self.user,
        )

        # Le stock disponible ne doit compter que lot1 (22 unités <= seuil 30)
        self.assertEqual(self.produit.stock_actuel, 22)
        self.assertTrue(self.produit.est_en_alerte_rupture)
        # Formule : Stock Max (100) - Stock Actuel (22) = 78
        self.assertEqual(self.produit.quantite_suggeree_commande, 78)

        suggestions = generer_suggestions_reapprovisionnement()
        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0]["quantite_suggeree"], 78)

    def test_purchase_order_reception_and_pmp_calculation(self) -> None:
        """
        Vérifie le cycle d'achat complet : création de commande, réception avec lot/péremption
        obligatoires, et recalcul du Prix Moyen Pondéré (PMP).
        """
        # Stock initial : 20 unités à PMP = 10.00 DA (Valeur = 200 DA)
        LotStock.objects.create(
            produit=self.produit,
            numero_lot="LOT-INIT",
            date_peremption=self.today + timedelta(days=200),
            quantite_disponible=20,
            statut=StatutLotChoices.ACTIF,
        )

        # Création d'une commande de 30 unités à 15.00 DA HT
        commande = creer_commande_achat_depuis_lignes(
            fournisseur_id=self.fournisseur.id,
            lignes_data=[
                {
                    "produit_id": self.produit.id,
                    "quantite": 30,
                    "prix_unitaire_ht": Decimal("15.00"),
                }
            ],
            utilisateur=self.user,
        )
        ligne = commande.lignes.first()
        self.assertIsNotNone(ligne)

        # 1. Test d'échec si numéro de lot manquant
        with self.assertRaises(ValidationError):
            receptionner_livraison_commande(
                commande_id=commande.id,
                receptions=[
                    {
                        "ligne_id": ligne.id,
                        "quantite_recue": 30,
                        "numero_lot": "",
                        "date_peremption": (self.today + timedelta(days=365)).isoformat(),
                    }
                ],
                utilisateur=self.user,
            )

        # 2. Réception valide de 30 unités à 15.00 DA HT
        # Nouveau PMP attendu = ((20 * 10.00) + (30 * 15.00)) / (20 + 30) = 650 / 50 = 13.00 DA
        commande_recue = receptionner_livraison_commande(
            commande_id=commande.id,
            receptions=[
                {
                    "ligne_id": ligne.id,
                    "quantite_recue": 30,
                    "numero_lot": "LOT-RECU-2027",
                    "date_peremption": (self.today + timedelta(days=365)).isoformat(),
                    "emplacement_physique": "Rayon A1",
                }
            ],
            utilisateur=self.user,
        )
        self.produit.refresh_from_db()
        self.assertEqual(commande_recue.statut, StatutCommandeChoices.RECUE)
        self.assertEqual(self.produit.stock_actuel, 50)
        self.assertEqual(self.produit.prix_moyen_pondere_ht, Decimal("13.00"))

    def test_rolling_inventory_and_immutable_audit_log(self) -> None:
        """
        Vérifie l'inventaire tournant avec justification obligatoire et l'interdiction
        absolue de supprimer un MouvementStock.
        """
        lot = LotStock.objects.create(
            produit=self.produit,
            numero_lot="LOT-INV-01",
            date_peremption=self.today + timedelta(days=150),
            quantite_disponible=40,
            statut=StatutLotChoices.ACTIF,
        )

        # Sans justification -> ValidationError
        with self.assertRaises(ValidationError):
            ajuster_inventaire_tournant(
                lot_id=lot.id,
                quantite_reelle_comptee=38,
                motif_justification="   ",
                utilisateur=self.user,
            )

        # Avec justification -> Succès et écart -2 enregistré
        mvt = ajuster_inventaire_tournant(
            lot_id=lot.id,
            quantite_reelle_comptee=38,
            motif_justification="2 comprimés endommagés constatés lors du comptage",
            utilisateur=self.user,
        )
        lot.refresh_from_db()
        self.assertEqual(lot.quantite_disponible, 38)
        self.assertEqual(mvt.quantite, -2)

        # Tentative de suppression du log d'audit -> PermissionDenied
        with self.assertRaises(PermissionDenied):
            mvt.delete()

    def test_dashboard_and_barcode_api_views(self) -> None:
        """Vérifie le chargement du cockpit Pharmacie et l'API JSON douchette code-barres."""
        self.client.force_login(self.user)
        resp = self.client.get(reverse("pharmacie:dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Pharmacie Hospitalière")

        api_resp = self.client.get(
            reverse("pharmacie:api_barcode", kwargs={"code_barres": "3400939999991"})
        )
        self.assertEqual(api_resp.status_code, 200)
        data = api_resp.json()
        self.assertTrue(data["found"])
        self.assertEqual(data["nom_commercial"], "Paracétamol Hospitalier")

    def test_excel_export_and_import_medicaments(self) -> None:
        """
        Vérifie l'exportation Excel (.xlsx) et l'importation Excel (.xlsx)
        de la liste des médicaments avec création automatique de lot FEFO initial.
        """
        self.client.force_login(self.user)

        # 1. Export Excel (.xlsx) de la liste des médicaments
        export_resp = self.client.get("/pharmacie/export/excel/?format=xlsx")
        self.assertEqual(export_resp.status_code, 200)
        self.assertEqual(
            export_resp["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        exported_rows = parse_excel_or_csv_bytes(export_resp.content, "catalogue.xlsx")
        self.assertGreaterEqual(len(exported_rows), 1)

        # 2. Importation d'un fichier Excel (.xlsx) contenant un nouveau médicament + lot initial
        headers = [
            "Code_CIP_EAN13",
            "DCI",
            "Nom_Commercial",
            "Dosage",
            "Forme_Galenique",
            "Categorie",
            "Prix_Achat_HT",
            "Prix_Vente_TTC",
            "Taux_TVA",
            "Stock_Minimum",
            "Stock_Maximum",
            "Quantite_Lot_Initial",
            "Numero_Lot_Initial",
            "Date_Peremption_Lot",
        ]
        rows = [
            [
                "6130099887766",
                "Azithromycine",
                "Zithromax DZ 500mg",
                "500 mg",
                "Comprimé pelliculé",
                "MEDICAMENT_REMBOURSABLE",
                "380.00",
                "520.00",
                "9.00",
                "20",
                "150",
                "65",
                "LOT-AZI-2028",
                "2028-09-30",
            ]
        ]
        xlsx_bytes = build_xlsx_bytes("Medicaments", headers, rows)
        upload = SimpleUploadedFile(
            "import_medicaments.xlsx",
            xlsx_bytes,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        import_resp = self.client.post("/pharmacie/import/excel/", {"excel_file": upload})
        self.assertEqual(import_resp.status_code, 302)

        imported_prod = ProduitPharmaceutique.objects.filter(code_cip_ean13="6130099887766").first()
        self.assertIsNotNone(imported_prod)
        self.assertEqual(imported_prod.dci, "Azithromycine")
        self.assertEqual(imported_prod.stock_actuel, 65)

    def test_excel_export_and_import_patients(self) -> None:
        """
        Vérifie l'exportation Excel (.xlsx) et l'importation Excel (.xlsx)
        de la liste des malades (Patients) avec génération automatique de l'IPP et d'un NIR valide.
        """
        self.client.force_login(self.user)

        # 1. Importation d'un fichier Excel (.xlsx) avec 2 malades
        headers = [
            "Nom",
            "Prenom",
            "Date_Naissance",
            "Sexe",
            "Groupe_Sanguin",
            "Telephone",
            "Wilaya",
            "Allergies_Connues",
        ]
        rows = [
            ["BOUZIDI", "Yacine", "1979-03-21", "M", "O+", "0551223344", "16 - Alger", "Aucune"],
            ["ZERROUKI", "Nadia", "1992-07-11", "F", "A-", "0662334455", "09 - Blida", "Aspirine"],
        ]
        xlsx_bytes = build_xlsx_bytes("Malades", headers, rows)
        upload = SimpleUploadedFile(
            "import_malades.xlsx",
            xlsx_bytes,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        import_resp = self.client.post("/core/patients/import/excel/", {"excel_file": upload})
        self.assertEqual(import_resp.status_code, 302)

        p1 = Patient.objects.filter(last_name="BOUZIDI", first_name="Yacine").first()
        p2 = Patient.objects.filter(last_name="ZERROUKI", first_name="Nadia").first()
        self.assertIsNotNone(p1)
        self.assertIsNotNone(p2)
        self.assertTrue(p1.ipp.startswith("IPP-"))
        self.assertEqual(len(p1.nir), 15)
        self.assertEqual(p2.known_allergies, "Aspirine")

        # 2. Exportation Excel (.xlsx) de la liste des malades
        export_resp = self.client.get("/core/patients/export/excel/?format=xlsx")
        self.assertEqual(export_resp.status_code, 200)
        exported_rows = parse_excel_or_csv_bytes(export_resp.content, "malades.xlsx")
        self.assertGreaterEqual(len(exported_rows), 2)

    def test_clinic_settings_module(self) -> None:
        """
        Vérifie le module de Paramètres de la Clinique (/core/clinic-settings/) :
        Adresse : 27 chemin Ahmed KARA - Bir Mourad Rais - Alger, Algerie
        Téléphone : +213 770 79 46 30
        Email : sidiyahiaclinique2@gmail.com
        """
        self.client.force_login(self.user)
        resp_get = self.client.get("/core/clinic-settings/")
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, "27 chemin Ahmed KARA - Bir Mourad Rais - Alger, Algerie")
        self.assertContains(resp_get, "+213 770 79 46 30")
        self.assertContains(resp_get, "sidiyahiaclinique2@gmail.com")
        self.assertContains(resp_get, "SARL CLINIQUE MÉDICO-CHIRURGICALE SIDI YAHIA 2")

        resp_post = self.client.post(
            "/core/clinic-settings/",
            {
                "nom_clinique": "Clinique Sidi Yahia 2",
                "raison_sociale": "SARL CLINIQUE MÉDICO-CHIRURGICALE SIDI YAHIA 2",
                "type_etablissement": "CLINIQUE_PRIVEE",
                "forme_juridique": "SARL au capital social de 50 000 000,00 DA",
                "adresse_complete": "27 chemin Ahmed KARA - Bir Mourad Rais - Alger, Algerie",
                "wilaya": "16 - Alger",
                "telephone": "+213 770 79 46 30",
                "email": "sidiyahiaclinique2@gmail.com",
                "nif": "002116099123456",
                "nis": "099916100654321",
                "rc": "16/00-1048291B21",
                "article_imposition": "16125849012",
            },
        )
        self.assertEqual(resp_post.status_code, 302)

    def test_reception_commande_avec_rangement_bac_wms(self) -> None:
        """
        Vérifie l'intégration de la Pharmacie dans la gestion d'entrepôt :
        - Lors de la réception de livraison d'un produit commandé, l'opérateur peut désigner un bac de rangement WMS.
        - Le bac est mis à jour : charge incrémentée, statut mis à jour et inventaire de bac créé.
        """
        from apps.entrepot.models import Warehouse, StorageBin, BinInventory, StorageBinStatus

        wh = Warehouse.objects.create(name="Pharmacie Centrale - Réserve", code="PH-RES-01")
        bin_wms = StorageBin.objects.create(
            code="BAC-PHARM-01",
            warehouse=wh,
            capacity=Decimal("200.00"),
            status=StorageBinStatus.AVAILABLE,
        )

        fournisseur = Fournisseur.objects.create(nom="Fournisseur Test WMS")
        produit = ProduitPharmaceutique.objects.create(
            code_cip_ean13="9998887776665",
            nom_commercial="Sérum Salé Isotonique",
            dci="Chlorure de Sodium",
            dosage="0.9% 500ml",
            forme_galenique="Poche perfusion",
            fournisseur_prefere=fournisseur,
            prix_achat_ht=Decimal("2.50"),
        )

        commande = CommandeAchat.objects.create(
            fournisseur=fournisseur,
            cree_par=self.user,
            statut=StatutCommandeChoices.ENVOYEE,
        )
        ligne = LigneCommandeAchat.objects.create(
            commande=commande,
            produit=produit,
            quantite_commandee=50,
            quantite_recue=0,
            prix_unitaire_achat_negocie=Decimal("2.50"),
        )

        # Réception via service avec rangement dans bin_wms
        receptions = [
            {
                "ligne_id": ligne.id,
                "quantite_recue": 50,
                "numero_lot": "LOT-SERUM-2026",
                "date_peremption": (timezone.localdate() + timedelta(days=500)).isoformat(),
                "emplacement_physique": "Rayon Perfusion",
                "storage_bin_id": bin_wms.id,
            }
        ]
        cmd_maj = receptionner_livraison_commande(commande.id, receptions, self.user)
        self.assertEqual(cmd_maj.statut, StatutCommandeChoices.RECUE)

        # Vérifier que le bac WMS a bien reçu les 50 unités
        bin_wms.refresh_from_db()
        self.assertEqual(bin_wms.current_load, Decimal("50.00"))
        self.assertEqual(bin_wms.status, StorageBinStatus.OCCUPIED)

        bin_inv = BinInventory.objects.get(bin=bin_wms, product=produit)
        self.assertEqual(bin_inv.quantity, 50)

        # Vérifier que le lot pharmaceutique pointe directement sur le bac
        lot_cree = LotStock.objects.get(produit=produit, numero_lot="LOT-SERUM-2026")
        self.assertEqual(lot_cree.storage_bin, bin_wms)
        self.assertIn("BAC-PHARM-01", lot_cree.emplacement_physique)

    def test_vue_affecter_lot_dans_bac_wms(self) -> None:
        """
        Vérifie le fonctionnement de la modale rapide /pharmacie/lot/<id>/assign-bin/ :
        - Déplacement d'un lot existant vers un bac WMS
        - Mise à jour de BinInventory et de la charge du bac
        - Retrait du bac
        """
        from apps.entrepot.models import Warehouse, StorageBin, BinInventory, StorageBinStatus

        wh = Warehouse.objects.create(name="Pharmacie Centrale 2", code="PH-RES-02")
        bin_dest = StorageBin.objects.create(
            code="BAC-FAST-01",
            warehouse=wh,
            capacity=Decimal("100.00"),
            status=StorageBinStatus.AVAILABLE,
        )

        prod = ProduitPharmaceutique.objects.create(
            code_cip_ean13="1112223334445",
            nom_commercial="Paracétamol Sirop",
            dci="Paracétamol",
            dosage="2.4%",
            forme_galenique="Flacon",
            prix_achat_ht=Decimal("5.00"),
        )
        lot = LotStock.objects.create(
            produit=prod,
            numero_lot="LOT-SIR-01",
            date_peremption=timezone.localdate() + timedelta(days=200),
            quantite_disponible=30,
            emplacement_physique="Rayon Sirop",
        )

        self.client.force_login(self.user)
        # 1. Affecter au bac BAC-FAST-01
        resp_post = self.client.post(
            f"/pharmacie/lot/{lot.id}/assign-bin/",
            {"storage_bin_id": bin_dest.id},
        )
        self.assertEqual(resp_post.status_code, 302)

        lot.refresh_from_db()
        bin_dest.refresh_from_db()
        self.assertEqual(lot.storage_bin, bin_dest)
        self.assertEqual(bin_dest.current_load, Decimal("30.00"))
        self.assertEqual(bin_dest.status, StorageBinStatus.OCCUPIED)

        bin_inv = BinInventory.objects.get(bin=bin_dest, product=prod)
        self.assertEqual(bin_inv.quantity, 30)

        # 2. Retirer du bac
        resp_retrait = self.client.post(
            f"/pharmacie/lot/{lot.id}/assign-bin/",
            {"storage_bin_id": ""},
        )
        self.assertEqual(resp_retrait.status_code, 302)
        lot.refresh_from_db()
        bin_dest.refresh_from_db()
        self.assertIsNone(lot.storage_bin)
        self.assertEqual(bin_dest.current_load, Decimal("0.00"))
        self.assertEqual(bin_dest.status, StorageBinStatus.AVAILABLE)




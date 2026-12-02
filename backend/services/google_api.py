"""Intégration Google Workspace via l'API Admin SDK Directory.

**Mode optionnel.** Le mode fichier (CSV bulk-import) reste disponible en
permanence et demeure le défaut — l'API n'est qu'un mode d'envoi
supplémentaire (§7.2 du prompt de refonte). Si les bibliothèques ne sont
pas installées ou la configuration absente, l'application fonctionne
exactement comme avant.

## Architecture

Le module sépare volontairement deux responsabilités :

- **Construction des payloads** (`payload_creation_utilisateur`, etc.) —
  fonctions pures, sans I/O, entièrement testables hors ligne.
- **Transport** (`ClientGoogle`) — les appels HTTP réels, qui ne peuvent
  être validés qu'avec de vraies credentials.

Cette séparation permet de vérifier la logique métier sans compte Google.

## Sécurité

- **Le fichier de credentials n'est jamais stocké en base.** Le paramètre
  `google.chemin_credentials` contient un *chemin* vers un fichier que
  l'utilisateur dépose lui-même. La clé privée reste sur le disque, sous
  la protection du système de fichiers.
- **Aucune suppression exposée.** Le prompt est explicite : « aucune
  suppression directe ». Le client ne propose que création, mise à jour
  et suspension. Une purge définitive se fait dans la console Google,
  après vérification humaine.
- Les mots de passe transitent en mémoire pour la création initiale et ne
  sont jamais journalisés ni persistés.

## Prérequis côté Google (à faire une fois)

1. Créer un projet Google Cloud, activer l'**Admin SDK API**.
2. Créer un **compte de service**, générer une clé JSON.
3. Dans Admin Google → Sécurité → Délégation à l'échelle du domaine :
   autoriser le client ID du compte de service sur les scopes ci-dessous.
4. Renseigner dans Paramètres le chemin du JSON et l'email d'un
   administrateur à impersonner.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

# Scopes minimaux : lecture/écriture des utilisateurs et des unités
# d'organisation. Volontairement sans scope de suppression de groupe ni
# d'accès aux données utilisateur (Drive, Gmail).
SCOPES = [
    "https://www.googleapis.com/auth/admin.directory.user",
    "https://www.googleapis.com/auth/admin.directory.orgunit",
    "https://www.googleapis.com/auth/admin.directory.group",
]
"""Le socle. Sans l'un d'eux, le mode API ne sert à rien."""

SCOPE_APPAREILS = "https://www.googleapis.com/auth/admin.directory.device.chromeos.readonly"

SCOPE_APPAREILS_ECRITURE = "https://www.googleapis.com/auth/admin.directory.device.chromeos"
"""Écrire l'étiquette, l'emplacement et l'unité d'organisation d'un
Chromebook — le geste qui suit un échange (accepté par Johann le 16/11/2026).

Comme l'audit, il a son propre jeton, demandé au moment d'écrire : le
réclamer avec le reste ferait perdre la lecture des Chromebooks à un
domaine qui ne l'a pas encore accordé."""

SCOPE_AUDIT = "https://www.googleapis.com/auth/admin.reports.audit.readonly"
"""Lire le journal d'audit : qui a changé un mot de passe, et quand.

Il n'entre **pas** dans les scopes optionnels : le réclamer avec le reste
ferait perdre aussi la lecture des Chromebooks à un domaine qui ne l'a pas
accordé. Il a son propre jeton, demandé seulement quand on lit l'audit."""


class DroitManquant(Exception):
    """La délégation n'accorde pas ce scope ; le message dit comment l'ajouter."""


SCOPES_OPTIONNELS = [SCOPE_APPAREILS]
"""Droits qu'un établissement peut ne pas avoir accordés.

Les réclamer sans qu'ils figurent dans la délégation fait échouer la
demande de jeton — pas la seule requête concernée, mais **toutes** :
Google refuse d'émettre un jeton pour un scope non autorisé. Le client
tente donc le socle plus les options, et retombe sur le socle seul si le
domaine n'en veut pas, en notant lesquels manquent.
"""

API_BASE = "https://admin.googleapis.com/admin/directory/v1"


# ---------------------------------------------------------------------------
# Disponibilité et configuration
# ---------------------------------------------------------------------------


def est_disponible() -> tuple[bool, str]:
    """Indique si les bibliothèques nécessaires sont présentes.

    Retourne `(disponible, message)`. L'import est fait ici plutôt qu'en
    tête de module pour que l'absence de la dépendance ne casse pas le
    démarrage du backend — le mode fichier doit rester utilisable.
    """
    try:
        import google.oauth2.service_account  # noqa: F401
        import googleapiclient.discovery  # noqa: F401
    except ImportError as e:
        return False, (
            "Bibliothèques Google absentes de cette installation "
            f"({e}). Le mode fichier reste disponible."
        )
    return True, "Bibliothèques Google disponibles"


@dataclass
class ConfigGoogle:
    active: bool
    chemin_credentials: str
    admin_impersonation: str

    @property
    def est_complete(self) -> bool:
        return bool(
            self.active and self.chemin_credentials and self.admin_impersonation
        )

    def valider(self) -> list[str]:
        """Retourne la liste des problèmes de configuration, vide si tout va bien."""
        problemes: list[str] = []
        if not self.active:
            problemes.append("Le mode API est désactivé dans les Paramètres.")
        if not self.chemin_credentials:
            problemes.append("Chemin du fichier de credentials non renseigné.")
        elif not Path(self.chemin_credentials).exists():
            problemes.append(
                f"Fichier de credentials introuvable : {self.chemin_credentials}"
            )
        if not self.admin_impersonation:
            problemes.append(
                "Email de l'administrateur à impersonner non renseigné "
                "(requis par la délégation à l'échelle du domaine)."
            )
        return problemes


def charger_config(session: Session) -> ConfigGoogle:
    """Lit la configuration Google depuis les Paramètres."""
    from backend.services.configuration import get_param

    return ConfigGoogle(
        active=bool(get_param(session, "google.api_active", False)),
        chemin_credentials=str(get_param(session, "google.chemin_credentials", "") or ""),
        admin_impersonation=str(
            get_param(session, "google.admin_impersonation", "") or ""
        ),
    )


# ---------------------------------------------------------------------------
# Construction des payloads — fonctions pures, testables hors ligne
# ---------------------------------------------------------------------------


def payload_creation_utilisateur(
    *,
    prenom: str,
    nom: str,
    email: str,
    org_unit_path: str,
    mot_de_passe: str,
    id_charlemagne: int | None = None,
    type_personne: str = "eleve",
    changer_mdp_a_la_connexion: bool = False,
) -> dict[str, Any]:
    """Corps de requête pour `users.insert`.

    Le mot de passe est transmis en clair dans la requête HTTPS — c'est ce
    qu'attend l'API. Il ne doit jamais être conservé côté appelant après
    l'appel.

    ## Pourquoi le changement à la première connexion est désactivé

    Le mot de passe ne vient pas de Google : **KoXo le génère**, l'annuaire
    le porte, et Google en reçoit une copie. C'est la règle du programme,
    et c'est ce qui permet à l'élève de n'en connaître qu'un seul — celui
    de la fiche que KoXo imprime.

    Forcer le changement à la première connexion le fait diverger dès la
    première session : l'élève se connecte à Google avec un mot de passe
    que ni l'annuaire ni sa fiche ne connaissent, et le programme n'a plus
    aucun moyen de les raccorder.

    Empêcher un élève de changer son mot de passe est un réglage d'unité
    d'organisation, dans la console d'administration — pas quelque chose
    que cette requête décide.
    """
    payload: dict[str, Any] = {
        "primaryEmail": email,
        "name": {"givenName": prenom, "familyName": nom},
        "password": mot_de_passe,
        "orgUnitPath": org_unit_path,
        "changePasswordAtNextLogin": changer_mdp_a_la_connexion,
    }
    if id_charlemagne is not None:
        # Employee ID = clé de rapprochement bidirectionnelle avec le référentiel
        payload["externalIds"] = [
            {"value": str(id_charlemagne), "type": "organization"}
        ]
        payload["organizations"] = [
            {
                "primary": True,
                "customType": "",
                "description": "eleve" if type_personne == "eleve" else "personnel",
            }
        ]
    return payload


def payload_deplacement_ou(*, org_unit_path: str) -> dict[str, Any]:
    """Corps de requête pour `users.update` limité au déplacement d'OU."""
    return {"orgUnitPath": org_unit_path}


def payload_suspension(*, suspendu: bool = True) -> dict[str, Any]:
    """Corps de requête pour suspendre (ou réactiver) un compte.

    La suspension est l'équivalent API de la mise en quarantaine : le
    compte existe toujours, ses données sont préservées, l'utilisateur ne
    peut plus se connecter. **Ce n'est pas une suppression.**
    """
    return {"suspended": suspendu}


def payload_membre_groupe(*, email: str, role: str = "MEMBER") -> dict[str, Any]:
    """Corps de requête pour `members.insert`."""
    return {"email": email, "role": role, "type": "USER"}


# ---------------------------------------------------------------------------
# Plan d'exécution — ce qui serait envoyé, calculé sans rien envoyer
# ---------------------------------------------------------------------------


@dataclass
class OperationGoogle:
    """Une opération unitaire à appliquer côté Google."""

    action: str  # "creer" | "deplacer" | "suspendre"
    email: str
    payload: dict[str, Any]
    libelle: str
    """Description lisible, affichable avant confirmation."""

    personne_id: int | None = None
    """Permet de reporter l'OU appliquée après exécution réussie."""

    ou_visee: str | None = None
    """OU que l'opération place — mémorisée en cas de succès."""


@dataclass
class PlanGoogle:
    """Ensemble d'opérations, à relire avant exécution."""

    operations: list[OperationGoogle] = field(default_factory=list)
    avertissements: list[str] = field(default_factory=list)

    @property
    def nb_creations(self) -> int:
        return sum(1 for o in self.operations if o.action == "creer")

    @property
    def nb_deplacements(self) -> int:
        return sum(1 for o in self.operations if o.action == "deplacer")

    @property
    def nb_suspensions(self) -> int:
        return sum(1 for o in self.operations if o.action == "suspendre")

    @property
    def nb_total(self) -> int:
        return len(self.operations)

    phase: str = "pre_rentree"
    """Phase de rentrée visée par les déplacements de ce plan."""

    nb_bloques: int = 0
    """Élèves sans OU calculable — le plan n'est pas exécutable tant qu'il
    en reste. Même règle que la bascule par CSV : pas de moitié."""

    @property
    def est_executable(self) -> bool:
        return self.nb_bloques == 0


def enregistrer_ou_appliquees(
    session: Session, mouvements: list[tuple[int, str]]
) -> int:
    """Mémorise les OU réellement appliquées via l'API.

    Pendant API de `bascule.enregistrer_bascule` : là où le canal CSV
    demande une confirmation manuelle (le programme n'a pas vu l'import),
    ici l'appel a répondu — on sait qu'il a abouti.

    Returns:
        Nombre de comptes mis à jour.
    """
    from backend.models import CompteCible

    if not mouvements:
        return 0

    ids = [pid for pid, _ in mouvements]
    comptes = {
        c.personne_id: c
        for c in session.query(CompteCible)
        .filter(CompteCible.cible == "google", CompteCible.personne_id.in_(ids))
        .all()
    }
    for personne_id, ou in mouvements:
        compte = comptes.get(personne_id)
        if compte is None:
            compte = CompteCible(
                personne_id=personne_id, cible="google", etat="actif"
            )
            session.add(compte)
            comptes[personne_id] = compte
        compte.ou_appliquee = ou
    session.commit()
    return len(mouvements)


def construire_plan(
    session: Session,
    *,
    site_id: int,
    type_personne: str,
    annee_cible_id: int,
    annee_source_id: int | None = None,
    mots_de_passe: dict[str, str] | None = None,
    phase: str = "pre_rentree",
    classes: list[str] | None = None,
) -> PlanGoogle:
    """Calcule les opérations Google à partir de la réconciliation.

    N'envoie rien — produit uniquement le plan, à relire puis exécuter
    explicitement. C'est le pendant API du CSV : même logique métier,
    autre canal.

    Args:
        annee_source_id: année précédente, nécessaire pour savoir qui entre
            et qui sort. **Facultative** : sans elle, le plan se limite aux
            déplacements d'unité d'organisation, qui n'en dépendent pas.
            C'est ce que demande l'écran de bascule, dont c'est tout l'objet
            — et y ajouter des suspensions sur la foi d'une année déduite
            serait une surprise désagréable derrière un bouton qui annonce
            un placement.
        mots_de_passe: `{login: mdp}` issu de la boucle KoXo, en mémoire.
            Un nouveau compte sans mot de passe disponible est signalé en
            avertissement et **exclu du plan** — créer un compte sans mot
            de passe défini n'aurait pas de sens.
        phase: `pre_rentree` (tout le monde dans l'OU d'attente du site) ou
            `definitive` (chacun dans l'OU de sa classe). Les déplacements
            sont calculés par `services.bascule`, le même que le canal CSV.
        classes: restreint les déplacements à ces classes. C'est le même
            filtre que celui de l'aperçu, passé au même service : ce qu'on
            a relu est exactement ce qui part.
    """
    from backend.models import Personne, Site
    from backend.services.bascule import PHASES
    from backend.services.exports_google import calculer_ou_sortants
    from backend.services.reconciliation import reconcilier

    if phase not in PHASES:
        raise ValueError(f"phase invalide : {phase!r}")

    site = session.query(Site).filter_by(id=site_id).one_or_none()
    if site is None:
        raise ValueError(f"Site introuvable : {site_id}")

    plan = PlanGoogle(phase=phase)
    mots_de_passe = mots_de_passe or {}
    emails_crees: set[str] = set()

    from backend.models import TableCorrespondance

    ou_par_classe = {
        tc.classe_code_court: (tc.ou_pre_rentree, tc.ou_definitive)
        for tc in session.query(TableCorrespondance).filter_by(site_id=site.id).all()
    }

    if annee_source_id is None:
        rapport = None
        plan.avertissements.append(
            "Aucune année de référence : ce plan ne porte que les "
            "déplacements. Les créations et les suspensions demandent de "
            "savoir qui entre et qui sort, ce qui suppose l'année précédente."
        )
    else:
        rapport = reconcilier(
            session, annee_source_id, annee_cible_id, type_personne=type_personne
        )

    def personne(pid: int) -> Personne | None:
        return session.query(Personne).filter_by(id=pid).one_or_none()

    # Créations
    for entree in (rapport.nouveaux if rapport else []):
        if entree.site_id != site.id:
            continue
        p = personne(entree.personne_id)
        if p is None or not p.email:
            plan.avertissements.append(
                f"{entree.cle_pivot} {entree.nom} : email non calculable, ignoré"
            )
            continue

        # Un compte créé pendant la pré-rentrée atterrit dans l'OU d'attente ;
        # créé le jour de la rentrée, directement dans celle de sa classe.
        ous = ou_par_classe.get(entree.classe_cible or "")
        ou = (ous[0] if phase == "pre_rentree" else ous[1]) if ous else site.prefixe_racine_ou()
        if ous is None and type_personne == "eleve":
            plan.avertissements.append(
                f"{entree.cle_pivot} {entree.nom} : classe "
                f"{entree.classe_cible!r} hors table, placé à la racine du site"
            )

        mdp = mots_de_passe.get(p.login)
        if not mdp:
            plan.avertissements.append(
                f"{entree.cle_pivot} {entree.nom} : aucun mot de passe KoXo "
                "disponible, création impossible"
            )
            continue

        plan.operations.append(
            OperationGoogle(
                action="creer",
                email=p.email,
                payload=payload_creation_utilisateur(
                    prenom=p.prenom,
                    nom=p.nom,
                    email=p.email,
                    org_unit_path=ou,
                    mot_de_passe=mdp,
                    id_charlemagne=p.id_charlemagne,
                    type_personne=type_personne,
                ),
                libelle=f"Créer {p.email} dans {ou}",
                personne_id=p.id,
                ou_visee=ou,
            )
        )
        emails_crees.add(p.email)

    # Déplacements — délégués au service de bascule, pour que les deux
    # canaux (CSV et API) disent exactement la même chose. Les calculer
    # séparément ici les ferait diverger à la première évolution.
    from backend.services.bascule import planifier_bascule

    bascule = planifier_bascule(
        session, annee_id=annee_cible_id, phase=phase, site_id=site.id,
        classes=classes,
    )
    plan.nb_bloques = bascule.nb_bloques
    for m in bascule.mouvements:
        if m.statut == "bloque":
            plan.avertissements.append(f"{m.cle_pivot} {m.nom} {m.prenom} : {m.motif}")
            continue
        if m.statut != "a_deplacer" or not m.email or not m.ou_visee:
            continue
        # Un compte créé dans ce même plan y arrive déjà : pas de doublon.
        if m.email in emails_crees:
            continue
        plan.operations.append(
            OperationGoogle(
                action="deplacer",
                email=m.email,
                payload=payload_deplacement_ou(org_unit_path=m.ou_visee),
                libelle=f"Déplacer {m.email} vers {m.ou_visee}",
                personne_id=m.personne_id,
                ou_visee=m.ou_visee,
            )
        )

    # Sortants — suspension + déplacement en OU d'archivage, jamais suppression
    ou_sortants = calculer_ou_sortants(session, site=site)
    for entree in (rapport.sortants if rapport else []):
        if entree.site_id != site.id:
            continue
        p = personne(entree.personne_id)
        if p is None or not p.email:
            continue
        plan.operations.append(
            OperationGoogle(
                action="suspendre",
                email=p.email,
                payload={**payload_suspension(), **payload_deplacement_ou(org_unit_path=ou_sortants)},
                libelle=f"Suspendre {p.email} et archiver dans {ou_sortants}",
            )
        )

    return plan


# ---------------------------------------------------------------------------
# Transport — non testable sans credentials réelles
# ---------------------------------------------------------------------------


@dataclass
class ResultatExecution:
    nb_reussies: int = 0
    nb_echecs: int = 0
    echecs: list[dict] = field(default_factory=list)

    @property
    def tout_reussi(self) -> bool:
        return self.nb_echecs == 0


# Codes que Google renvoie quand il est momentanément indisponible ou qu'on
# le sollicite trop vite. Ils n'indiquent aucune erreur de notre part et
# disparaissent d'eux-mêmes ; abandonner un relevé de 2700 comptes pour l'un
# d'eux serait une perte sèche.
CODES_PASSAGERS = frozenset({403, 429, 500, 502, 503, 504})
TENTATIVES = 5


def _est_passager(erreur: Exception) -> bool:
    statut = getattr(getattr(erreur, "resp", None), "status", None)
    try:
        return int(statut) in CODES_PASSAGERS
    except (TypeError, ValueError):
        return False


def reessayer(appel, *, tentatives: int = TENTATIVES, pause=None):
    """Rejoue `appel` tant que Google répond par une indisponibilité.

    L'attente double à chaque essai. Une erreur qui n'est pas passagère —
    une OU absente, un droit manquant — remonte immédiatement : la
    réessayer ne ferait que retarder le diagnostic.
    """
    import time

    attente = 2.0
    for essai in range(tentatives):
        try:
            return appel()
        except Exception as e:
            if essai == tentatives - 1 or not _est_passager(e):
                raise
            (pause or time.sleep)(attente)
            attente *= 2


def _fin_des_mises_a_jour(appareil: dict) -> str | None:
    """La date de fin des mises à jour Chrome OS, en `AAAA-MM-JJ`.

    Google l'a d'abord donnée en millisecondes (`autoUpdateExpiration`),
    puis en date (`autoUpdateThrough`). On prend la seconde quand elle
    existe, la première sinon.
    """
    from datetime import datetime, timezone

    a_travers = appareil.get("autoUpdateThrough")
    if a_travers:
        return str(a_travers)[:10]
    expiration = appareil.get("autoUpdateExpiration")
    if expiration:
        try:
            return (
                datetime.fromtimestamp(int(expiration) / 1000, tz=timezone.utc)
                .date()
                .isoformat()
            )
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    return None


class ClientGoogle:
    """Client Admin SDK Directory.

    Instancié uniquement quand la configuration est complète. Toute erreur
    de configuration est levée à la construction plutôt qu'au premier appel,
    pour échouer tôt et clairement.
    """

    def __init__(self, config: ConfigGoogle) -> None:
        problemes = config.valider()
        if problemes:
            raise ValueError(" ; ".join(problemes))

        disponible, message = est_disponible()
        if not disponible:
            raise ValueError(message)

        from google.oauth2 import service_account  # type: ignore[import-not-found]
        from googleapiclient.discovery import build  # type: ignore[import-not-found]

        def deleguer(scopes):
            """Jeton délégué pour cette liste de scopes, ou une exception."""
            brutes = service_account.Credentials.from_service_account_file(
                config.chemin_credentials, scopes=scopes
            )
            # Délégation à l'échelle du domaine : le compte de service agit
            # au nom d'un administrateur réel.
            deleguees = brutes.with_subject(config.admin_impersonation)
            # Forcer l'obtention du jeton ici : sans cela, un scope refusé
            # ne se manifesterait qu'à la première requête, et le repli
            # arriverait trop tard.
            from google.auth.transport.requests import Request  # type: ignore

            deleguees.refresh(Request())
            return deleguees

        self._deleguer = deleguer
        self.scopes_absents: list[str] = []
        try:
            credentials = deleguer(SCOPES + SCOPES_OPTIONNELS)
        except Exception:
            credentials = deleguer(SCOPES)
            self.scopes_absents = list(SCOPES_OPTIONNELS)

        self._service = build("admin", "directory_v1", credentials=credentials)

    @property
    def appareils_disponibles(self) -> bool:
        """Faux tant que le droit de lecture des Chromebooks n'est pas accordé."""
        return SCOPE_APPAREILS not in self.scopes_absents

    def tester_connexion(self) -> dict[str, Any]:
        """Vérifie que les credentials fonctionnent — lecture seule.

        Récupère un seul utilisateur : suffisant pour valider l'auth, les
        scopes et la délégation, sans rien modifier.
        """
        reponse = (
            self._service.users()
            .list(customer="my_customer", maxResults=1)
            .execute()
        )
        return {
            "ok": True,
            "nb_utilisateurs_visibles": len(reponse.get("users", [])),
        }

    def lire_utilisateur(self, email: str):
        """État réel d'un compte : son OU et sa suspension.

        Lecture seule. Sert à vérifier qu'un sortant a bien été archivé,
        plutôt que de faire confiance à ce que le programme a mémorisé.
        Un compte absent n'est pas une erreur : il a pu être supprimé.
        """
        from backend.services.sortants import ConstatGoogle

        try:
            u = (
                self._service.users()
                .get(userKey=email, projection="basic")
                .execute()
            )
        except Exception as e:  # pragma: no cover — dépend du réseau
            texte = str(e)
            if "404" in texte or "notFound" in texte:
                return ConstatGoogle(existe=False)
            return ConstatGoogle(existe=False, erreur=f"{type(e).__name__}: {e}")
        return ConstatGoogle(
            existe=True,
            ou=u.get("orgUnitPath"),
            suspendu=bool(u.get("suspended", False)),
        )

    def adresse_prise(self, adresse: str) -> bool | None:
        """Un compte, un alias ou un groupe porte-t-il déjà cette adresse ? Lecture seule.

        Google refuse de créer un compte sur l'adresse d'un groupe autant que
        sur celle d'un autre compte : les deux se vérifient. `users.get`
        trouve aussi un alias. `None` si Google n'a pas répondu.
        """
        def absent(e: Exception) -> bool:
            texte = str(e)
            return "404" in texte or "notFound" in texte or "Resource Not Found" in texte

        try:
            self._service.users().get(userKey=adresse, projection="basic").execute()
            return True
        except Exception as e:  # pragma: no cover — dépend du réseau
            if not absent(e):
                return None
        try:
            self._service.groups().get(groupKey=adresse).execute()
            return True
        except Exception as e:  # pragma: no cover — dépend du réseau
            return False if absent(e) else None

    def lire_utilisateurs(self, adresses: list[str]) -> dict[str, dict | None]:
        """Décrit quelques comptes, un appel par adresse. Lecture seule.

        Sert à vérifier ce qu'un import a réellement produit : l'unité
        d'organisation atteinte, l'état du compte, et si Google réclamera un
        changement de mot de passe — que `lister_utilisateurs` ne rapporte
        pas, parce qu'il n'en a pas besoin pour ses parcours de branche.

        Une adresse inconnue vaut `None` plutôt qu'une erreur : c'est un
        résultat, et c'est même celui qu'on redoute.
        """
        from googleapiclient.errors import HttpError

        resultats: dict[str, dict | None] = {}
        for adresse in adresses:
            cle = (adresse or "").strip().lower()
            if not cle:
                continue
            try:
                u = reessayer(
                    lambda: self._service.users().get(userKey=cle).execute()
                )
            except HttpError as e:
                if getattr(e, "status_code", None) == 404 or "404" in str(e):
                    resultats[cle] = None
                    continue
                raise
            resultats[cle] = {
                "email": (u.get("primaryEmail") or "").lower(),
                "id": u.get("id"),
                "ou": u.get("orgUnitPath") or "",
                "suspendu": bool(u.get("suspended", False)),
                "changement_mdp_exige": bool(
                    u.get("changePasswordAtNextLogin", False)
                ),
                "nom": (u.get("name") or {}).get("familyName") or "",
                "prenom": (u.get("name") or {}).get("givenName") or "",
                "date_creation": u.get("creationTime"),
                "derniere_connexion": u.get("lastLoginTime"),
            }
        return resultats

    def lister_utilisateurs(self, prefixe_ou: str | None = None) -> list[dict]:
        """Tous les comptes du domaine, filtrés sur un préfixe d'OU.

        L'API n'offre pas de recherche par sous-arbre : `orgUnitPath=` ne
        matche que l'OU exacte. On parcourt donc le domaine et on filtre par
        préfixe côté client — quelques appels paginés pour un établissement,
        et cela couvre d'un coup toute une branche et ses classes.

        Lecture seule.
        """
        utilisateurs: list[dict] = []
        jeton = None
        while True:
            reponse = reessayer(
                lambda: self._service.users()
                .list(
                    customer="my_customer",
                    maxResults=500,
                    projection="basic",
                    orderBy="email",
                    pageToken=jeton,
                )
                .execute()
            )
            for u in reponse.get("users", []):
                ou = u.get("orgUnitPath") or ""
                if prefixe_ou and not ou.startswith(prefixe_ou):
                    continue
                utilisateurs.append(
                    {
                        "email": (u.get("primaryEmail") or "").lower(),
                        # L'identifiant immuable du compte : il survit à un
                        # changement d'adresse, que le relevé garde.
                        "id": u.get("id"),
                        # Un compte répond aussi à ses alias. Sans eux, une
                        # adresse d'alias enregistrée au référentiel passait
                        # pour introuvable, et le contrôle la signalait comme
                        # divergente alors que le compte existe bel et bien.
                        "alias": sorted(
                            {
                                a.lower()
                                for a in (u.get("aliases") or [])
                                + (u.get("nonEditableAliases") or [])
                                if a
                            }
                        ),
                        "ou": ou,
                        "suspendu": bool(u.get("suspended", False)),
                        "nom": (u.get("name") or {}).get("familyName") or "",
                        "prenom": (u.get("name") or {}).get("givenName") or "",
                        "derniere_connexion": u.get("lastLoginTime"),
                        # L'identifiant Charlemagne inscrit dans le compte.
                        # C'est lui qui a trahi le compte écrasé : deux
                        # homonymes, un seul compte, et l'identifiant du
                        # second posé sur le compte du premier par un import
                        # de masse. Sans le lire, rien ne distingue les deux.
                        "id_externe": next(
                            (
                                x.get("value")
                                for x in (u.get("externalIds") or [])
                                if x.get("value")
                            ),
                            None,
                        ),
                    }
                )
            jeton = reponse.get("nextPageToken")
            if not jeton:
                break
        return utilisateurs

    # ------------------------------------------------------------------
    # Unités d'organisation
    # ------------------------------------------------------------------

    def lister_ou(self) -> list[str]:
        """Tous les chemins d'OU du domaine. Lecture seule."""
        rep = (
            self._service.orgunits()
            .list(customerId="my_customer", type="all")
            .execute()
        )
        return [o["orgUnitPath"] for o in rep.get("organizationUnits", [])]

    def creer_ou(self, chemin: str) -> None:
        """Crée une OU. Le parent doit exister — d'où l'ordre du plan.

        Google veut le parent et le nom séparément, pas un chemin complet.
        """
        parent, _, nom = chemin.rstrip("/").rpartition("/")
        self._service.orgunits().insert(
            customerId="my_customer",
            body={"name": nom, "parentOrgUnitPath": parent or "/"},
        ).execute()

    def renommer_ou(self, chemin: str, nouveau_nom: str) -> None:
        """Renomme une OU **en place** : son contenu et ses sous-OU suivent.

        C'est ce qui permet de recycler l'arbre d'une année révolue plutôt
        que de recréer ses dizaines de classes une à une.
        """
        self._service.orgunits().update(
            customerId="my_customer",
            orgUnitPath=chemin.lstrip("/"),
            body={"name": nouveau_nom},
        ).execute()

    # ------------------------------------------------------------------
    # Groupes
    # ------------------------------------------------------------------

    def lister_membres(self, groupe: str) -> list[str]:
        """Adresses des membres d'un groupe. Lecture seule."""
        membres: list[str] = []
        jeton = None
        while True:
            rep = reessayer(
                lambda: self._service.members()
                .list(groupKey=groupe, maxResults=200, pageToken=jeton)
                .execute()
            )
            for m in rep.get("members", []):
                adresse = (m.get("email") or "").lower()
                if adresse:
                    membres.append(adresse)
            jeton = rep.get("nextPageToken")
            if not jeton:
                break
        return membres

    def lister_appareils(self) -> list[dict]:
        """Tous les Chromebooks du domaine. Lecture seule.

        `projection="FULL"` pour obtenir les annotations et les derniers
        utilisateurs : c'est là que l'établissement range l'information
        qui n'existe nulle part ailleurs.
        """
        appareils: list[dict] = []
        jeton = None
        while True:
            rep = reessayer(
                lambda: self._service.chromeosdevices()
                .list(
                    customerId="my_customer",
                    maxResults=200,
                    projection="FULL",
                    pageToken=jeton,
                )
                .execute()
            )
            for a in rep.get("chromeosdevices", []):
                appareils.append(
                    {
                        "serie": a.get("serialNumber") or "",
                        "modele": a.get("model") or "",
                        "ou": a.get("orgUnitPath") or "",
                        "statut": a.get("status") or "",
                        "etiquette": (a.get("annotatedAssetId") or "").strip(),
                        "utilisateur_annote": (a.get("annotatedUser") or "").strip(),
                        "emplacement": (a.get("annotatedLocation") or "").strip(),
                        "derniers_utilisateurs": [
                            (u.get("email") or "").lower()
                            for u in (a.get("recentUsers") or [])
                            if u.get("email")
                        ],
                        "derniere_synchro": a.get("lastSync"),
                        "device_id": a.get("deviceId") or "",
                        "fin_maj": _fin_des_mises_a_jour(a),
                    }
                )
            jeton = rep.get("nextPageToken")
            if not jeton:
                break
        return appareils

    def _service_appareils_ecriture(self):
        """Un client Directory muni du droit d'écrire sur les Chromebooks.

        Raises:
            DroitManquant: la délégation n'accorde pas `SCOPE_APPAREILS_ECRITURE`.
        """
        if getattr(self, "_ecriture_appareils", None) is not None:
            return self._ecriture_appareils
        from googleapiclient.discovery import build  # type: ignore[import-not-found]

        try:
            credentials = self._deleguer([SCOPE_APPAREILS_ECRITURE])
        except Exception as e:
            raise DroitManquant(
                "Google refuse d'écrire l'étiquette : la délégation du compte "
                "de service ne comprend pas ce droit. Dans la console "
                "d'administration Google → Sécurité → Accès et contrôle des "
                "données → Commandes des API → Délégation au niveau du "
                "domaine, modifie le client du programme et ajoute le champ "
                f"d'application {SCOPE_APPAREILS_ECRITURE} à ceux qui y sont "
                f"déjà. ({type(e).__name__})"
            ) from None
        self._ecriture_appareils = build(
            "admin", "directory_v1", credentials=credentials, cache_discovery=False
        )
        return self._ecriture_appareils

    def annoter_appareil(
        self,
        device_id: str,
        *,
        etiquette: str | None = None,
        emplacement: str | None = None,
    ) -> None:
        """Écrit l'étiquette et/ou l'emplacement d'un Chromebook.

        `patch` et non `update` : un `update` remet à vide les champs qu'on
        ne lui donne pas, et effacerait l'emplacement en écrivant
        l'étiquette. `None` laisse le champ tel qu'il est.
        """
        corps = {}
        if etiquette is not None:
            corps["annotatedAssetId"] = etiquette
        if emplacement is not None:
            corps["annotatedLocation"] = emplacement
        if not corps:
            return
        service = self._service_appareils_ecriture()
        reessayer(
            lambda: service.chromeosdevices()
            .patch(customerId="my_customer", deviceId=device_id, body=corps)
            .execute()
        )

    def deplacer_appareil(self, device_id: str, ou: str) -> None:
        """Range un Chromebook dans une autre unité d'organisation."""
        service = self._service_appareils_ecriture()
        reessayer(
            lambda: service.chromeosdevices()
            .moveDevicesToOu(
                customerId="my_customer",
                orgUnitPath=ou,
                body={"deviceIds": [device_id]},
            )
            .execute()
        )

    def creer_groupe(self, adresse: str, nom: str, description: str = "") -> None:
        """Crée un groupe. Échoue si l'adresse est déjà prise.

        Une adresse de groupe déclarée dans la Table mais absente de Google
        bloque toute la composition de sa classe : les ajouts échouent un par
        un, sans que rien ne l'ait annoncé. Créer le groupe lève ce blocage —
        mais reste un geste distinct de la synchronisation, parce qu'il fait
        naître une adresse de messagerie, ce qu'ajouter un membre ne fait pas.
        """
        self._service.groups().insert(
            body={"email": adresse, "name": nom, "description": description}
        ).execute()

    def lister_groupes(self) -> list[dict]:
        """Tous les groupes du domaine : adresse et nom. Lecture seule.

        Pendant de `lister_ou` pour les groupes. Sert à refuser une
        destination inexistante d'un seul coup, avant d'envoyer quoi que ce
        soit : sans cette liste, une adresse mal recopiée ne se découvre
        qu'au premier ajout refusé, puis au deuxième, puis au trentième.
        """
        groupes: list[dict] = []
        jeton = None
        while True:
            rep = reessayer(
                lambda: self._service.groups()
                .list(customer="my_customer", maxResults=200, pageToken=jeton)
                .execute()
            )
            for g in rep.get("groups", []):
                adresse = (g.get("email") or "").lower()
                if adresse:
                    groupes.append({"adresse": adresse, "nom": g.get("name") or ""})
            jeton = rep.get("nextPageToken")
            if not jeton:
                break
        return groupes

    def lister_groupes_de(self, email: str) -> list[str]:
        """Les groupes dont cette adresse est membre. Lecture seule.

        Répond à une question que `lister_membres` ne sait pas poser :
        « où est-il, celui-là ? ». Sans elle, on ne peut retirer un élève
        que des groupes qu'on a devinés — et l'on devine mal : le groupe
        d'où il faut le sortir est celui où il **est**, pas celui que sa
        classe de l'an dernier laisse supposer.
        """
        groupes: list[str] = []
        jeton = None
        while True:
            rep = reessayer(
                lambda: self._service.groups()
                .list(userKey=email, maxResults=200, pageToken=jeton)
                .execute()
            )
            for g in rep.get("groups", []):
                adresse = (g.get("email") or "").lower()
                if adresse:
                    groupes.append(adresse)
            jeton = rep.get("nextPageToken")
            if not jeton:
                break
        return groupes

    def imposer_mot_de_passe(self, email: str, mot_de_passe: str) -> None:
        """Donne à un compte existant le mot de passe fourni.

        Une **écriture** : ne s'appelle que sur le clic de l'utilisateur,
        après confirmation. Le mot de passe traverse la requête HTTPS et
        n'est gardé nulle part ; Google ne demandera pas de le changer à la
        connexion suivante — c'est celui de KoXo, il doit le rester.
        """
        self._service.users().update(
            userKey=email,
            body={"password": mot_de_passe, "changePasswordAtNextLogin": False},
        ).execute()

    def changements_de_mot_de_passe(self, depuis: str) -> list[dict]:
        """Qui a changé un mot de passe Google depuis cette date. Lecture seule.

        Google ne rend aucun mot de passe et ne permet d'en éprouver aucun :
        c'est voulu. Son journal d'audit dit en revanche **qui** en a changé
        un, et **quand** — l'élève lui-même (`password_edit`) ou un
        administrateur (`CHANGE_PASSWORD`). Un mot de passe changé par
        l'élève n'est plus celui de KoXo.

        Args:
            depuis: date ISO (`2026-08-01`). Google garde environ six mois.

        Raises:
            DroitManquant: la délégation n'accorde pas `SCOPE_AUDIT`.
        """
        from googleapiclient.discovery import build  # type: ignore[import-not-found]

        try:
            credentials = self._deleguer([SCOPE_AUDIT])
        except Exception as e:
            raise DroitManquant(
                "Google refuse de lire son journal d'audit : la délégation du "
                "compte de service ne comprend pas ce droit. Dans la console "
                "d'administration Google → Sécurité → Accès et contrôle des "
                "données → Commandes des API → Délégation au niveau du domaine, "
                "modifie le client du programme et ajoute le champ d'application "
                f"{SCOPE_AUDIT} à ceux qui y sont déjà. ({type(e).__name__})"
            ) from None
        rapports = build("admin", "reports_v1", credentials=credentials, cache_discovery=False)
        debut = f"{depuis}T00:00:00.000Z" if "T" not in depuis else depuis

        def parcourir(application: str, evenement: str):
            jeton = None
            while True:
                reponse = reessayer(
                    lambda: rapports.activities().list(
                        userKey="all", applicationName=application,
                        eventName=evenement, startTime=debut,
                        maxResults=1000, pageToken=jeton,
                    ).execute()
                )
                yield from reponse.get("items", [])
                jeton = reponse.get("nextPageToken")
                if not jeton:
                    return

        changements: list[dict] = []
        for item in parcourir("user_accounts", "password_edit"):
            qui = ((item.get("actor") or {}).get("email") or "").lower()
            if qui:
                changements.append({
                    "email": qui, "quand": (item.get("id") or {}).get("time"),
                    "par": qui, "par_l_utilisateur": True,
                })
        for item in parcourir("admin", "CHANGE_PASSWORD"):
            acteur = ((item.get("actor") or {}).get("email") or "").lower()
            for ev in item.get("events") or []:
                cible = next(
                    (p.get("value") for p in ev.get("parameters") or []
                     if p.get("name") == "USER_EMAIL"),
                    None,
                )
                if cible:
                    changements.append({
                        "email": cible.lower(), "quand": (item.get("id") or {}).get("time"),
                        "par": acteur, "par_l_utilisateur": False,
                    })
        return changements

    def creer_utilisateur(self, payload: dict) -> dict:
        """Crée un compte et rend ce que Google en dit — son identifiant
        compris. Lève si Google refuse : un 409 dit qu'il existe déjà."""
        return self._service.users().insert(body=payload).execute()

    def ajouter_membre(self, groupe: str, email: str) -> None:
        self._service.members().insert(
            groupKey=groupe, body=payload_membre_groupe(email=email)
        ).execute()

    def retirer_membre(self, groupe: str, email: str) -> None:
        """Retire un membre. Ne supprime pas le compte, seulement l'appartenance."""
        self._service.members().delete(groupKey=groupe, memberKey=email).execute()

    def appliquer_operation(self, operation: OperationGoogle) -> None:
        """Envoie une opération unitaire. Lève si Google la refuse.

        Extrait de `executer_plan` pour que l'exécution suivie puisse
        traiter les opérations une par une et rendre compte de chacune.
        """
        if operation.action == "creer":
            self._service.users().insert(body=operation.payload).execute()
        else:
            self._service.users().update(
                userKey=operation.email, body=operation.payload
            ).execute()

    def executer_plan(self, plan: PlanGoogle, session=None) -> ResultatExecution:
        """Applique les opérations du plan, une par une.

        Les échecs sont collectés sans interrompre le traitement : un
        compte en erreur ne doit pas bloquer les suivants. Le détail permet
        de rejouer uniquement ce qui a échoué.

        Args:
            session: si fournie, l'OU appliquée est mémorisée pour chaque
                opération **réussie**. Sans cela, un déplacement fait par
                l'API resterait invisible du canal CSV, qui le reproposerait
                indéfiniment. Seuls les succès sont enregistrés : une
                opération en échec n'a rien changé côté Google.
        """
        resultat = ResultatExecution()
        appliquees: list[tuple[int, str]] = []

        for operation in plan.operations:
            try:
                self.appliquer_operation(operation)
                resultat.nb_reussies += 1
                if operation.personne_id and operation.ou_visee:
                    appliquees.append((operation.personne_id, operation.ou_visee))
            except Exception as e:  # pragma: no cover — dépend du réseau
                resultat.nb_echecs += 1
                resultat.echecs.append(
                    {
                        "email": operation.email,
                        "action": operation.action,
                        "erreur": str(e),
                    }
                )

        if session is not None and appliquees:
            enregistrer_ou_appliquees(session, appliquees)
        return resultat

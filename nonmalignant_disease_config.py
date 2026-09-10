"""Additive nonmalignant scopes; existing cancer aliases and risks stay separate."""
from __future__ import annotations

import re
import unicodedata

DISEASES = {
    "Chronic obstructive pulmonary disease (COPD)": {
        "aliases": (
            "chronic obstructive pulmonary disease",
            "chronic obstructive pulmonary diseases",
            "COPD",
            "chronic obstructive lung disease",
            "chronic obstructive airway disease",
            "chronic airflow obstruction",
            "airflow obstruction, chronic",
            "COAD",
        ),
        "mesh_terms": ("Pulmonary Disease, Chronic Obstructive",),
        "scope_note": (
            "Require the requested COPD incidence outcome. Chronic bronchitis or "
            "emphysema alone is not equivalent to COPD; generic obstructive lung "
            "disease must not substitute for COPD."
        ),
    },
    "Idiopathic pulmonary fibrosis (IPF)": {
        "aliases": (
            "idiopathic pulmonary fibrosis",
            "idiopathic pulmonary fibroses",
            "pulmonary fibrosis, idiopathic",
            "IPF",
            "cryptogenic fibrosing alveolitis",
            "cryptogenic fibrosing alveolitides",
            "idiopathic fibrosing alveolitis",
            "familial idiopathic pulmonary fibrosis",
        ),
        "mesh_terms": ("Idiopathic Pulmonary Fibrosis",),
        "scope_note": (
            "Require the requested idiopathic pulmonary fibrosis incidence outcome. "
            "Pulmonary fibrosis, usual interstitial pneumonia, or UIP alone does "
            "not establish IPF."
        ),
    },
}
NEW_DISEASES = tuple(DISEASES)
CAMPAIGN_DIRECTORY = "nonmalignant_extension_2026-09-10"


def _key(value):
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[\W_]+", "", text)


def canonical_name(value):
    """Resolve exact new-scope names/aliases; never accept substring matches."""
    key = _key(value)
    matches = [name for name, record in DISEASES.items()
               if key in {_key(name), *(_key(alias) for alias in record["aliases"])}]
    if len(matches) != 1:
        raise ValueError(f"Unknown or ambiguous nonmalignant disease {value!r}.")
    return matches[0]


def is_new_disease(value):
    try:
        canonical_name(value)
        return True
    except ValueError:
        return False


def disease_catalog():
    return tuple({"canonical_name": name, **record, "lifetime_risk": None}
                 for name, record in DISEASES.items())


def disease_queries():
    """Exact disease components for the existing exposure × disease builder.

    MeSH headings are explicit ontology fields rather than display names. The
    resulting components are passed to monthly_evidence_update.build_search_jobs;
    no exposure, date, study-design, or PubMed transport logic is changed here.
    """
    return {
        name: " OR ".join([
            *(f'"{term}"[MeSH Terms]' for term in record["mesh_terms"]),
            *(f'"{term}"[Title/Abstract]' for term in record["aliases"]),
        ])
        for name, record in DISEASES.items()
    }

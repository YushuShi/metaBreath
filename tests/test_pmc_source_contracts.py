import unittest
from unittest.mock import patch

from scripts.pmc_html_source import (
    validate_and_extract_pmc_html,
    validate_pmc_html_receipt,
)
from scripts import pmc_pdf_contract


class PmcSourceContractTests(unittest.TestCase):
    @staticmethod
    def article_html(*, pmid: str = "123", narrative: bool = True) -> bytes:
        url = "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/"
        abstract = "Abstract evidence. " * 350
        body = "Complete methods, results, and discussion evidence. " * 350
        narrative_markup = (
            f"<section id='methods'><h2>Methods</h2><p>{body}</p>"
            f"<p>{body}</p><p>{body}</p></section>"
            if narrative
            else ""
        )
        return f"""<html><head>
        <link rel="canonical" href="{url}">
        <meta name="citation_pmid" content="{pmid}">
        <meta name="citation_title" content="Complete PMC article">
        <meta name="citation_fulltext_html_url" content="{url}">
        </head><body><div class="pmc-article-section"
        data-article-db="pmc" data-article-id="PMC123">
        <main id="main-content"><article><section class="body main-article-body">
        <section class="abstract"><h2>Abstract</h2><p>{abstract}</p></section>
        {narrative_markup}<section class="ref-list"><p>{body}</p></section>
        </section></article></main></div></body></html>""".encode()

    @staticmethod
    def pdf_link_html() -> bytes:
        url = "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/"
        return f"""<html><head><link rel="canonical" href="{url}">
        <meta name="citation_pmid" content="123">
        <meta name="citation_title" content="Complete PMC article">
        <meta name="citation_doi" content="10.1000/example">
        <meta name="citation_fulltext_html_url" content="{url}">
        <meta name="citation_pdf_url" content="{url}pdf/article.pdf">
        </head><body><div class="pmc-article-section"
        data-article-id="PMC123"></div></body></html>""".encode()

    @staticmethod
    def pdf_inspection() -> dict:
        first = "Complete PMC article. " + "Substantive evidence. " * 300
        second = "Results and discussion. " * 300
        return {
            "versions": {
                "pdfinfo": pmc_pdf_contract.PINNED_POPPLER_VERSION,
                "pdftotext": pmc_pdf_contract.PINNED_POPPLER_VERSION,
                "pdfdetach": pmc_pdf_contract.PINNED_POPPLER_VERSION,
            },
            "info": {
                "Pages": "2",
                "Encrypted": "no",
                "JavaScript": "no",
                "Form": "none",
                "PDF version": "1.4",
            },
            "javascript": "",
            "urls_sha256": "0" * 64,
            "embedded_file_count": 0,
            "pages": [first, second],
            "text": first + "\n\n" + second,
        }

    def test_html_is_identity_bound_and_receipt_is_exact(self):
        html = self.article_html()
        text, receipt = validate_and_extract_pmc_html(
            html, expected_pmcid="PMC123", expected_pmid="123"
        )
        revalidated, exact_receipt = validate_pmc_html_receipt(
            html,
            text,
            receipt,
            expected_pmcid="PMC123",
            expected_pmid="123",
        )
        self.assertEqual(revalidated, text)
        self.assertEqual(exact_receipt, receipt)
        with self.assertRaisesRegex(ValueError, "PMID identity mismatch"):
            validate_and_extract_pmc_html(
                self.article_html(pmid="999"),
                expected_pmcid="PMC123",
                expected_pmid="123",
            )
        with self.assertRaisesRegex(ValueError, "non-abstract"):
            validate_and_extract_pmc_html(
                self.article_html(narrative=False),
                expected_pmcid="PMC123",
                expected_pmid="123",
            )

    def test_pdf_is_official_link_identity_bound_and_receipt_is_exact(self):
        html = self.pdf_link_html()
        pdf = b"%PDF-1.4\n" + b"x" * 20_000 + b"\n%%EOF"
        with patch.object(
            pmc_pdf_contract, "inspect_pdf", return_value=self.pdf_inspection()
        ):
            text, receipt = pmc_pdf_contract.validate_and_extract_pmc_pdf(
                html,
                pdf,
                expected_pmcid="PMC123",
                expected_pmid="123",
                expected_title="Complete PMC article",
                expected_doi="10.1000/example",
            )
            revalidated, exact_receipt = pmc_pdf_contract.validate_pmc_pdf_receipt(
                html,
                pdf,
                (text + "\n").encode("utf-8"),
                receipt,
                expected_pmcid="PMC123",
                expected_pmid="123",
                expected_title="Complete PMC article",
                expected_doi="10.1000/example",
            )
        self.assertEqual(revalidated, text)
        self.assertEqual(exact_receipt, receipt)
        tampered = dict(receipt)
        tampered["pmid"] = "999"
        with self.assertRaisesRegex(
            pmc_pdf_contract.PmcPdfContractError, "receipt digest is invalid"
        ):
            pmc_pdf_contract.validate_pmc_pdf_receipt(
                html,
                pdf,
                (text + "\n").encode("utf-8"),
                tampered,
                expected_pmcid="PMC123",
                expected_pmid="123",
                expected_title="Complete PMC article",
                expected_doi="10.1000/example",
            )


if __name__ == "__main__":
    unittest.main()

import copy
import json
import os
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import api_reference
import docs_markdown
import build


class HTMLInventory(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.links = []
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.append(attrs["id"])
        if tag == "a":
            self.links.append(attrs.get("href", ""))
        if tag == "script":
            self.scripts.append(attrs)


SPEC = {
    "openapi": "3.1.0",
    "info": {"title": "Test", "version": "1.2.3", "description": "Test API."},
    "security": [{"session": []}],
    "tags": [{"name": "Notes", "description": "Notes."}],
    "paths": {
        "/api/notes/{id}": {
            "post": {
                "operationId": "saveNote",
                "summary": "Save a note",
                "tags": ["Notes"],
                "parameters": [
                    {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}, "example": "n1"},
                    {"$ref": "#/components/parameters/VaultProtocol"},
                    {"name": "dry", "in": "query", "schema": {"type": "boolean"}, "example": True},
                ],
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/Note"},
                            "example": {"title": "It's here"},
                        }
                    }
                },
                "responses": {
                    "200": {
                        "description": "Saved.",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/Note"},
                                "example": {"title": "It's here"},
                            }
                        },
                    },
                    "409": {
                        "description": "Conflict.",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/Error"},
                                "examples": {
                                    "note_revision_conflict": {
                                        "summary": "The note changed.",
                                        "value": {"code": "note_revision_conflict", "error": "x"},
                                    }
                                },
                            }
                        },
                    },
                },
            }
        }
    },
    "components": {
        "securitySchemes": {"session": {"type": "apiKey", "in": "cookie", "name": "session", "description": "Cookie."}},
        "headers": {"SetSession": {"description": "Renewed cookie.", "schema": {"type": "string"}}},
        "parameters": {
            "VaultProtocol": {"name": "X-Vylk-Vault-Protocol", "in": "header", "description": "Encrypted vaults.", "schema": {"type": "string", "const": "1"}}
        },
        "schemas": {
            "Note": {
                "type": "object",
                "required": ["title"],
                "properties": {"title": {"type": "string"}, "body": {"$ref": "#/components/schemas/Envelope"}},
            },
            "Envelope": {"title": "Envelope", "type": "object", "properties": {"v": {"type": "integer", "const": 1}}},
            "Error": {"type": "object", "description": "Errors.", "properties": {"code": {"type": "string"}, "error": {"type": "string"}}},
        },
    },
}
GUIDE = "# Client guide\n\nUse `session` cookies.\n\n## Sync\n\nNever discard pending edits.\n"
TEMPLATE = (build.ROOT / "scripts/api-template.html").read_text()
NAV = [("index.html", "Getting started"), ("api/index.html", "HTTP API reference"), ("api/client-protocol.html", "Client guide")]


class ReferenceTests(unittest.TestCase):
    def test_local_references_and_unique_routes(self):
        api_reference.validate_specification(SPEC)
        broken = copy.deepcopy(SPEC)
        broken["paths"]["/api/notes/{id}"]["post"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]["$ref"] = "https://invalid/schema"
        with self.assertRaises(ValueError):
            api_reference.validate_specification(broken)
        broken = copy.deepcopy(SPEC)
        broken["paths"]["/api/notes/{id}"]["post"]["tags"] = ["Undeclared"]
        with self.assertRaises(ValueError):
            api_reference.validate_specification(broken)

    def test_reference_has_all_subsections_and_resolving_anchors(self):
        html = api_reference.render_reference(SPEC, TEMPLATE, NAV)
        for section in (
            "Request headers",
            "Path parameters",
            "Query parameters",
            "Request body",
            "Responses",
            "Response headers",
            "Response body",
            "Example request",
            "Example response",
        ):
            self.assertIn(f"<h4>{section}</h4>", html)
        inventory = HTMLInventory()
        inventory.feed(html)
        self.assertEqual(len(inventory.ids), len(set(inventory.ids)))
        for href in inventory.links:
            if href.startswith("#"):
                self.assertIn(href[1:], inventory.ids)
        self.assertIn("object-envelope", inventory.ids)
        self.assertEqual(inventory.scripts, [])
        self.assertIn("../style.css", html)
        self.assertIn("JetBrains+Mono", html)
        self.assertNotIn("{{", html)

    def test_tables_and_examples_follow_the_specification(self):
        html = api_reference.render_reference(SPEC, TEMPLATE, NAV)
        self.assertIn("<th scope=\"col\">Key</th><th scope=\"col\">Value</th><th scope=\"col\">Description</th>", html)
        self.assertIn("<td><code>title</code></td><td>string, required</td>", html)
        self.assertIn("<td><code>X-Vylk-Vault-Protocol</code></td><td><code>1</code></td>", html)
        self.assertIn("<td><code>409</code></td><td><code>note_revision_conflict</code></td><td>The note changed.</td>", html)
        self.assertIn("curl -X POST &#x27;http://localhost:8080/api/notes/n1?dry=True&#x27;", html)
        # A single quote in the body must not end the shell argument.
        self.assertIn("It&#x27;\\&#x27;&#x27;s here", html)
        self.assertIn("HTTP/1.1 200 OK\nContent-Type: application/json; charset=utf-8", html)

    def test_guide_escapes_html_and_rejects_unsafe_links(self):
        html = api_reference.render_guide(
            GUIDE + "\n<script>bad()</script>\n", SPEC, TEMPLATE, NAV
        )
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("<code>session</code>", html)
        with self.assertRaises(ValueError):
            docs_markdown.inline("[bad](javascript:alert)")
        with self.assertRaises(ValueError):
            api_reference.render_guide(
                GUIDE + "\n> unsupported quote\n", SPEC, TEMPLATE, NAV
            )

    def test_preview_is_explicit(self):
        self.assertIn(
            "Local preview", api_reference.render_reference(SPEC, TEMPLATE, NAV, True)
        )
        self.assertNotIn(
            "Local preview", api_reference.render_reference(SPEC, TEMPLATE, NAV, False)
        )

    def test_guide_lists_and_fenced_code(self):
        html = api_reference.render_guide(
            GUIDE + '\n- One\n- Two\n\n1. First\n2. Second\n\n```json\n{"a":1}\n```\n',
            SPEC,
            TEMPLATE, NAV,
        )
        self.assertIn("<ul><li>One</li><li>Two</li></ul>", html)
        self.assertIn("<ol><li>First</li><li>Second</li></ol>", html)
        self.assertIn("<pre><code>{&quot;a&quot;:1}</code></pre>", html)
        self.assertIn('aria-current="location"', html)


class BuildTests(unittest.TestCase):
    def test_missing_release_source_has_actionable_error_without_retries(self):
        url = "https://example.test/v3.0.4/docs/api/openapi.json"
        error = HTTPError(url, 404, "Not Found", {}, None)
        with patch.object(build, "urlopen", side_effect=error) as fetch:
            with self.assertRaisesRegex(
                ValueError, "Publish a release containing docs/"
            ):
                build.download(url)
            fetch.assert_called_once()

    def test_latest_release_not_main_determines_source(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(
                build, "download", return_value='{"tag_name":"v1.2.3"}'
            ) as fetch,
        ):
            self.assertEqual(build.release_version(), "1.2.3")
            fetch.assert_called_once()
            self.assertTrue(
                fetch.call_args.args[0].startswith(build.RELEASE_URL + "?build=")
            )

    def test_remote_documents_use_one_tag(self):
        def fetch(url):
            if url.endswith("/VERSION"):
                return "1.2.3\n"
            if url.endswith("openapi.json"):
                return json.dumps(SPEC)
            return GUIDE

        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(build, "download", side_effect=fetch) as download,
        ):
            spec, guide, pages, local = build.documentation("1.2.3")
            self.assertEqual(spec["info"]["version"], "1.2.3")
            self.assertEqual(guide, GUIDE)
            self.assertEqual(set(pages), {name for name, _, _ in build.PAGES})
            self.assertFalse(local)
            self.assertEqual(len(download.call_args_list), 3 + len(build.PAGES))
            self.assertTrue(
                all("/v1.2.3/" in call.args[0] for call in download.call_args_list)
            )

    def test_agent_pages_are_those_llms_txt_links(self):
        index = (
            "# vylk\n\n- [App](https://vylk.app/docs/llms/app.md): notes\n"
            "- [API](https://vylk.app/docs/api/openapi.json)\n"
        )
        files = {"llms.txt": index, "llms/app.md": "# App\n"}

        def fetch(url):
            name = url.removeprefix(f"{build.SOURCE_URL}/v1.2.3/docs/")
            if name not in files:
                raise build.MissingSource(name)
            return files[name]

        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(build, "download", side_effect=fetch),
        ):
            self.assertEqual(build.agent_documentation("1.2.3"), files)
            del files["llms/app.md"]
            with self.assertRaises(build.MissingSource):
                build.agent_documentation("1.2.3")
            # A release from before llms.txt.
            files.clear()
            self.assertEqual(build.agent_documentation("1.2.3"), {})

    def test_mismatched_source_fails_without_fallback(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(
                build,
                "download",
                side_effect=["9.9.9", json.dumps(SPEC), GUIDE] + [GUIDE] * len(build.PAGES),
            ) as download,
        ):
            with self.assertRaises(ValueError):
                build.documentation("1.2.3")
            self.assertEqual(download.call_count, 3 + len(build.PAGES))

    def test_failed_acquisition_preserves_previous_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "dist").mkdir()
            marker = root / "dist/index.html"
            marker.write_text("previous build")
            with (
                patch.object(build, "ROOT", root),
                patch.object(build, "release_version", return_value="1.2.3"),
                patch.object(
                    build, "documentation", side_effect=OSError("download failed")
                ),
                self.assertRaises(OSError),
            ):
                build.build()
            self.assertEqual(marker.read_text(), "previous build")

    def test_invalid_version_cannot_be_used_as_a_source_ref(self):
        for version in ("../main", "3.0.4\n", "v3.0.4", "3.0.4-beta"):
            with (
                self.subTest(version=version),
                patch.dict(os.environ, {"VYLK_VERSION": version}, clear=True),
                self.assertRaises(ValueError),
            ):
                build.release_version()


if __name__ == "__main__":
    unittest.main()

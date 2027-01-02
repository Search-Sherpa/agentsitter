"""Unit and F-1 negative-control tests for `agentsitter gitscan` and `agentsitter envkeys`."""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from agentsitter import cli, envkeys


def _run_cli(argv):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def _init_repo(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)


class GitscanCliTests(unittest.TestCase):
    def test_staged_clean_exits_zero(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            (repo / "notes.txt").write_text("plain documentation\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "notes.txt"], check=True)

            code, out, err = _run_cli(["gitscan", "--staged", "--cwd", str(repo)])
            self.assertEqual(code, 0, err)
            self.assertIn("0 findings", out)
            self.assertEqual(err, "")

    def test_staged_planted_secret_exits_one_and_hides_secret_text(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            # Assemble synthetic secret at runtime so this test file stays clean.
            planted = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
            (repo / "leak.txt").write_text(f"token = {planted}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "leak.txt"], check=True)

            code, out, err = _run_cli(["gitscan", "--staged", "--cwd", str(repo)])
            self.assertEqual(code, 1)
            self.assertNotIn(planted, out)
            self.assertNotIn(planted, err)
            self.assertIn("leak.txt", err)

    def test_staged_scans_index_blob_not_working_tree(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            planted = "ghp_" + "ZyXwVuTsRqPoNmLkJiHgFeDcBa9876543210"
            target = repo / "staged.txt"
            target.write_text(f"token = {planted}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "staged.txt"], check=True)
            # Overwrite working tree with clean text; staged blob still holds the secret.
            target.write_text("clean now\n", encoding="utf-8")

            code, out, err = _run_cli(["gitscan", "--staged", "--cwd", str(repo), "--json"])
            self.assertEqual(code, 1)
            self.assertNotIn(planted, out)
            self.assertNotIn(planted, err)
            payload = json.loads(out)
            self.assertEqual(payload["scanned"], 1)
            self.assertTrue(payload["findings"])

    def test_paths_planted_pem_exits_one_and_hides_body(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "key.txt"
            header = "-----BEGIN " + "PRIVATE KEY-----"
            body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"
            f.write_text(f"{header}\n{body}\n", encoding="utf-8")

            code, out, err = _run_cli(["gitscan", "--paths", str(f)])
            self.assertEqual(code, 1)
            self.assertNotIn(body, out)
            self.assertNotIn(body, err)

    def test_missing_path_exits_two(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "does-not-exist.txt"
            code, _, err = _run_cli(["gitscan", "--paths", str(missing)])
            self.assertEqual(code, 2)
            self.assertIn("cannot read", err)


class EnvkeysCliTests(unittest.TestCase):
    def test_parses_keys_only_and_ignores_multiline_pem_and_base64_padding(self):
        # F-1 negative control: multiline double-quoted JSON with a PEM private key AND a
        # final alphanumeric base64 line ending in `=` that naive regex greps would print.
        tail_line = "".join(["Alpha", "Numeric", "Base64", "TailWith", "HostAnd", "SshSubstrings", "1234="])
        json_tail = "".join(["Unquoted", "JsonBase64", "LineEnding", "InPad", "5678="])
        pem_header = "-----BEGIN " + "PRIVATE KEY-----"
        pem_footer = "-----END " + "PRIVATE KEY-----"
        content = (
            "# comment with FAKE_COMMENT_KEY=1\n"
            "export CPANEL_HOST=example.invalid\n"
            "GOOGLE_SA_KEY_JSON=\"{\n"
            f"  \\\"private_key\\\": \\\"{pem_header}\\\\n{tail_line}\\\\n{pem_footer}\\\\n\\\"\n"
            "}\"\n"
            "RAW_PEM='\n"
            f"{pem_header}\n"
            f"{tail_line}\n"
            f"{pem_footer}\n"
            "'\n"
            "UNQUOTED_JSON={\n"
            f"  \"blob\": \"{json_tail}\",\n"
            f"{json_tail}\n"
            "}\n"
            "SSH_USER=operator\n"
        )
        keys = envkeys.parse_env_keys(content)
        self.assertEqual(keys, ["CPANEL_HOST", "GOOGLE_SA_KEY_JSON", "RAW_PEM", "SSH_USER", "UNQUOTED_JSON"])

        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            env_file.write_text(content, encoding="utf-8")

            code, out, err = _run_cli(["envkeys", str(env_file), "--match", "HOST|SSH|KEY"])
            self.assertEqual(code, 0, err)
            lines = out.splitlines()
            self.assertEqual(lines, ["CPANEL_HOST", "GOOGLE_SA_KEY_JSON", "SSH_USER"])
            self.assertNotIn(tail_line, out)
            self.assertNotIn(json_tail, out)
            self.assertNotIn(pem_header, out)

    def test_missing_file_and_invalid_regex_exit_two(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "missing.env"
            code, _, _ = _run_cli(["envkeys", str(missing)])
            self.assertEqual(code, 2)

            present = Path(td) / "ok.env"
            present.write_text("ALPHA=1\n", encoding="utf-8")
            code, _, err = _run_cli(["envkeys", str(present), "--match", "[unclosed"])
            self.assertEqual(code, 2)
            self.assertIn("invalid --match regex", err)


if __name__ == "__main__":
    unittest.main()

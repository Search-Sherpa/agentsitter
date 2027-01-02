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

    def test_staged_scans_type_changed_symlink_to_file(self):
        if os.name == "nt":
            self.skipTest("symlinks may require developer mode on Windows")
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            target = repo / "link_or_file.txt"
            target.symlink_to("other.txt")
            subprocess.run(["git", "-C", str(repo), "add", "link_or_file.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "add link"], check=True)
            planted = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz9988776655"
            target.unlink()
            target.write_text(f"token = {planted}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "link_or_file.txt"], check=True)

            code, out, err = _run_cli(["gitscan", "--staged", "--cwd", str(repo)])
            self.assertEqual(code, 1)
            self.assertNotIn(planted, out)
            self.assertNotIn(planted, err)
            self.assertIn("link_or_file.txt", err)

    def test_staged_crafted_colon_filename_reads_own_blob(self):
        if os.name == "nt":
            self.skipTest("colon in filename is invalid on Windows")
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            (repo / "notes.txt").write_text("clean file\n", encoding="utf-8")
            planted = "ghp_" + "MnOpQrStUvWxYzAbCdEfGhIjKl1122334455"
            (repo / "0:notes.txt").write_text(f"token = {planted}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "notes.txt", "0:notes.txt"], check=True)

            code, out, err = _run_cli(["gitscan", "--staged", "--cwd", str(repo)])
            self.assertEqual(code, 1)
            self.assertNotIn(planted, out)
            self.assertNotIn(planted, err)
            self.assertIn("0:notes.txt", err)

    def test_staged_submodule_gitlink_is_skipped_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            fake_commit = "a" * 40
            subprocess.run(
                ["git", "-C", str(repo), "update-index", "--add", "--cacheinfo", f"160000,{fake_commit},submod"],
                check=True,
            )
            code, out, err = _run_cli(["gitscan", "--staged", "--cwd", str(repo)])
            self.assertEqual(code, 0, err)
            self.assertIn("0 findings", out)

    def test_staged_ignores_diff_relative_from_subdirectory(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            subprocess.run(["git", "-C", str(repo), "config", "diff.relative", "true"], check=True)
            sub = repo / "sub"
            sub.mkdir()
            (sub / "ok.txt").write_text("clean\n", encoding="utf-8")
            planted = "ghp_" + "PqRsTuVwXyZaBcDeFgHiJkLmNo5544332211"
            (repo / "top_secret.txt").write_text(f"token = {planted}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "sub/ok.txt", "top_secret.txt"], check=True)

            code, out, err = _run_cli(["gitscan", "--staged", "--cwd", str(sub)])
            self.assertEqual(code, 1)
            self.assertNotIn(planted, out)
            self.assertNotIn(planted, err)
            self.assertIn("top_secret.txt", err)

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

    def test_ignores_backtick_multiline_and_unquoted_pem_and_base64_pad_lines(self):
        backtick_tail = "".join(["Backtick", "Multiline", "Base64Tail", "WithHost", "9876="])
        pem_tail = "".join(["Unquoted", "PemBody", "Base64Tail", "WithSsh", "5432=="])
        pem_header = "-----BEGIN " + "PRIVATE KEY-----"
        pem_footer = "-----END " + "PRIVATE KEY-----"
        content = (
            "BACKTICK_VAL=`line one\n"
            f"{backtick_tail}\n"
            "`\n"
            f"UNQUOTED_PEM={pem_header}\n"
            f"{pem_tail}\n"
            f"{pem_footer}\n"
            f"{pem_tail}\n"
            "VALID_KEY=ok\n"
        )
        keys = envkeys.parse_env_keys(content)
        self.assertEqual(keys, ["BACKTICK_VAL", "UNQUOTED_PEM", "VALID_KEY"])
        self.assertNotIn(backtick_tail.rstrip("="), keys)
        self.assertNotIn(pem_tail.rstrip("="), keys)

    def test_ignores_short_and_single_case_continuation_tails_and_unbalanced_brace(self):
        # Short mixed-case and all-uppercase base64 padding tails after continuation lines
        # must never be emitted as keys, and an unbalanced `{` must not swallow later keys.
        content = (
            "UNQUOTED_BLOB=firstline\n"
            "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC\n"
            "QUJDRA==\n"
            "aB3dEf9=\n"
            "\n"
            "BROKEN_JSON={\n"
            "AFTER_BROKEN=real_value\n"
        )
        keys = envkeys.parse_env_keys(content)
        self.assertEqual(keys, ["AFTER_BROKEN", "BROKEN_JSON", "UNQUOTED_BLOB"])
        self.assertNotIn("QUJDRA", keys)
        self.assertNotIn("aB3dEf9", keys)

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

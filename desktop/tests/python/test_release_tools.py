"""Release gates use synthetic GitHub responses and disposable installers."""

from contextlib import redirect_stdout
from copy import deepcopy
import hashlib
import io
import importlib.util
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import Mock, patch

TOOLBOX_TEST_TAGS = ()
ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "packaging/windows")]
import accept_installer
import release_ci
import release_github as github
import release_publish as publisher
import release_yank


TAG = "v0.1.49"
COMMIT = "a" * 40
PATCH = "ElectricityToolbox-0.1.48-to-0.1.49-windows-x64.patch.tar.xz"


class Response(io.BytesIO):
    status = 200


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.files = {}
        self.draft = dict(tag_name=TAG, draft=True, prerelease=False, assets=[], id=12, body="说明")
        self.api.repo = f"/repos/{github.REPOSITORY}"
        self.api.token = "synthetic"
        self.api.tag_commit.return_value = COMMIT
        self.api.releases.return_value = []
        self.api.version_tags.return_value = []
        verified = patch.object(publisher.subprocess, "run")
        self.provenance = verified.start()
        self.addCleanup(verified.stop)
        self.api.release.side_effect = lambda tag, **kwargs: deepcopy(self.draft)
        self.api.json.side_effect = self.api_json
        self.api.asset.side_effect = lambda ident: Response(self.files[ident])
        self.api.request.side_effect = lambda *args, **kwargs: Response()
        self.run_item = dict(id=20, head_sha=COMMIT, head_branch=TAG, event="push",
                             run_attempt=1, status="completed", conclusion="success")
        self.add_pair(publisher.installer_name(TAG), b"MZinstaller")
        asset = self.add_pair(PATCH, b"delta")
        self.add_pair(publisher.INDEX, self.index(asset))
        source = dict(commit=COMMIT, dirty=False, development=False, signing="unsigned", full_only=False)
        self.add(f"source-{TAG[1:]}.json", json.dumps(source).encode())
        self.seal()
        stdout = redirect_stdout(io.StringIO())
        stdout.__enter__()
        self.addCleanup(stdout.__exit__, None, None, None)

    @staticmethod
    def index(asset):
        return json.dumps(dict(format=1, platform="windows-x64", version=TAG[1:], patches=[
            dict(base="0.1.48", target=TAG[1:], **{key: asset[key] for key in ("name", "size", "digest", "browser_download_url")}),
        ])).encode()

    def api_json(self, path, method="GET", data=None, **kwargs):
        if method == "PATCH":
            self.draft.update(data)
            if data.get("draft") is False:
                for asset in self.draft["assets"]:
                    asset["browser_download_url"] = asset["browser_download_url"].replace("untagged-test", TAG)
            return deepcopy(self.draft)
        if path.startswith("/compare/"):
            return {"status": "ahead", "behind_by": 0}
        if path == "/releases/latest":
            return self.api.releases.return_value[0]
        if path.startswith("/actions/workflows/windows-desktop.yml/runs"):
            return {"workflow_runs": [dict(self.run_item, head_branch="main", conclusion="success")]}
        if path.endswith("/jobs"):
            return {"jobs": [dict(name=name, conclusion="success")
                             for name in ("build-and-verify", "publish-draft")]}
        self.assertIn("release.yml/runs", path)
        self.assertIn(f"head_sha={COMMIT}", path)
        return {"workflow_runs": [self.run_item]}

    def seal(self):
        self.draft["assets"] = [asset for asset in self.draft["assets"] if asset["name"] != publisher.PROOF]
        contents = publisher.proof_contents(TAG, COMMIT, self.draft["body"], publisher.asset_map(self.draft))
        self.add(publisher.PROOF, json.dumps(contents).encode())

    def add(self, name, data):
        ident = len(self.files) + 1
        self.files[ident] = data
        asset = dict(id=ident, name=name, state="uploaded", digest="sha256:" + hashlib.sha256(data).hexdigest(),
                     size=len(data), browser_download_url=f"https://github.com/{github.REPOSITORY}/releases/download/{TAG}/{name}")
        self.draft["assets"].append(asset)
        return asset

    def add_pair(self, name, data):
        asset = self.add(name, data)
        self.add(name + ".sha256", f"{asset['digest'][7:]}  {name}\n".encode())
        return asset

    def test_default_dry_run_then_apply_and_probe_public_with_no_credentials(self):
        publisher.publish(self.api, TAG)
        self.api.request.assert_not_called()
        self.assertFalse(any(len(call.args) > 1 for call in self.api.json.call_args_list))
        for asset in self.draft["assets"]:
            asset["browser_download_url"] = asset["browser_download_url"].replace(TAG, "untagged-test")
        publisher.publish(self.api, TAG, apply=True)
        self.api.json.assert_any_call("/releases/12", "PATCH", {"draft": False})
        self.assertFalse(self.draft["draft"])
        self.assertEqual(self.api.request.call_count, len(self.files))
        self.assertTrue(all(call.kwargs == {"public": True} for call in self.api.request.call_args_list))

    def test_workflow_polling_ignores_unrelated_tag_and_waits_for_success(self):
        response = {"workflow_runs": [dict(self.run_item, head_branch="v0.1.50")]}
        self.api.json.side_effect = [response, {"workflow_runs": [self.run_item]}, self.api_json("/jobs")]
        with patch.object(publisher.time, "sleep") as sleep:
            publisher.wait_for_success(self.api, TAG, COMMIT, wait=True)
        sleep.assert_called_once()

    def test_unsuccessful_workflow_never_touches_release(self):
        self.run_item["conclusion"] = "failure"
        with self.assertRaisesRegex(github.ReleaseError, "未通过"):
            publisher.publish(self.api, TAG, apply=True)
        self.api.release.assert_not_called()

    def test_public_release_cannot_be_overwritten(self):
        self.draft["draft"] = False
        with self.assertRaisesRegex(github.ReleaseError, "尚未公开"):
            publisher.publish(self.api, TAG, apply=True)
        self.api.asset.assert_not_called()

    def test_corrupted_download_and_missing_patch_are_hard_failures(self):
        name = publisher.installer_name(TAG)
        asset = next(item for item in self.draft["assets"] if item["name"] == name)
        self.files[asset["id"]] = b"MZincorrect"
        with self.assertRaisesRegex(github.ReleaseError, "摘要不一致"):
            publisher.publish(self.api, TAG, apply=True)
        self.draft["assets"] = [item for item in self.draft["assets"] if item["name"] != PATCH]
        self.seal()
        with self.assertRaisesRegex(github.ReleaseError, "缺失"):
            publisher.publish(self.api, TAG, apply=True)
        self.assertTrue(self.draft["draft"])

    def test_sidecar_digest_must_match_even_when_github_digest_is_valid(self):
        name = PATCH + ".sha256"
        self.draft["assets"] = [item for item in self.draft["assets"] if item["name"] != name]
        self.add(name, f"{'c' * 64}  {PATCH}\n".encode())
        self.seal()
        with self.assertRaisesRegex(github.ReleaseError, "SHA-256 文件"):
            publisher.publish(self.api, TAG, apply=True)
        self.assertTrue(self.draft["draft"])

    def test_explicit_full_only_has_empty_index_and_no_patch_assets(self):
        self.draft["assets"] = self.draft["assets"][:2]
        self.add_pair(publisher.INDEX, json.dumps(dict(format=1, platform="windows-x64",
                                                      version=TAG[1:], patches=[])).encode())
        self.add(f"source-{TAG[1:]}.json", json.dumps(dict(commit=COMMIT, dirty=False, development=False,
                                                          signing="unsigned", full_only=True)).encode())
        self.seal()
        publisher.publish(self.api, TAG)
        self.assertTrue(self.draft["draft"])

    def test_publication_rejects_unattested_or_edited_draft(self):
        self.provenance.side_effect = subprocess.CalledProcessError(1, "gh")
        with self.assertRaisesRegex(github.ReleaseError, "构建证明校验失败"):
            publisher.publish(self.api, TAG, apply=True)
        self.provenance.side_effect = None
        self.draft["body"] += "已篡改"
        with self.assertRaisesRegex(github.ReleaseError, "与构建证明不一致"):
            publisher.publish(self.api, TAG, apply=True)
        self.assertTrue(self.draft["draft"])

    def test_valid_github_digest_for_replaced_source_still_fails_proof(self):
        name = f"source-{TAG[1:]}.json"
        self.draft["assets"] = [item for item in self.draft["assets"] if item["name"] != name]
        self.add(name, json.dumps(dict(commit="b" * 40, dirty=False, development=False,
                                       signing="unsigned", full_only=False)).encode())
        with self.assertRaisesRegex(github.ReleaseError, "与构建证明不一致"):
            publisher.publish(self.api, TAG, apply=True)

    def test_successful_rehearsal_cannot_authorize_publication(self):
        responses = [{"workflow_runs": [self.run_item]},
                     {"jobs": [{"name": "build-and-verify", "conclusion": "success"},
                               {"name": "publish-draft", "conclusion": "skipped"}]}]
        self.api.json.side_effect = responses
        with self.assertRaisesRegex(github.ReleaseError, "草稿任务"):
            publisher.wait_for_success(self.api, TAG, COMMIT, wait=False)

    def test_candidate_rejects_duplicate_higher_tag_and_foreign_commit(self):
        self.api.releases.return_value = [dict(tag_name=TAG, draft=False)]
        with self.assertRaisesRegex(github.ReleaseError, "已公开"):
            publisher.check_candidate(self.api, TAG)
        self.api.releases.return_value = []
        self.api.version_tags.return_value = ["v0.2.0"]
        with self.assertRaisesRegex(github.ReleaseError, "递增"):
            publisher.check_candidate(self.api, TAG)
        self.api.version_tags.return_value = []
        self.api.json.side_effect = None
        self.api.json.return_value = {"status": "diverged", "behind_by": 1}
        with self.assertRaisesRegex(github.ReleaseError, "不属于"):
            publisher.check_candidate(self.api, TAG)

    def test_yank_is_idempotent_and_retains_existing_assets_and_body(self):
        self.draft["draft"] = False
        fallback = dict(tag_name="v0.1.48", draft=False, prerelease=False,
                        assets=[dict(self.draft["assets"][0], name=publisher.installer_name("v0.1.48"))])
        self.api.releases.return_value = [fallback]
        old = deepcopy(self.draft)
        release_yank.yank(self.api, TAG)
        self.api.json.assert_not_called()
        release_yank.yank(self.api, TAG, apply=True)
        release_yank.yank(self.api, TAG, apply=True)
        self.assertEqual(sum(call.args[1:2] == ("PATCH",) for call in self.api.json.call_args_list), 1)
        self.assertTrue(self.draft["prerelease"])
        self.assertFalse(self.draft["draft"])
        self.assertEqual(self.draft["assets"], old["assets"])
        self.assertEqual(self.draft["body"], release_yank.NOTICE + "\n\n" + old["body"])

    def test_release_ci_chooses_prior_stable_and_rejects_public_draft_upload(self):
        self.api.releases.return_value = [
            dict(tag_name="v0.1.46", draft=False, prerelease=False),
            dict(tag_name="v0.1.47", draft=False, prerelease=True),
            dict(tag_name="v0.1.48", draft=False, prerelease=False),
            dict(tag_name="v0.1.50", draft=False, prerelease=False),
        ]
        self.assertEqual(release_ci.previous_stable(self.api, TAG)["tag_name"], "v0.1.48")
        self.draft["draft"] = False
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            notes = root / "notes.md"
            notes.write_text("说明", encoding="utf-8")
            (root / f"source-{TAG[1:]}.json").write_text(
                json.dumps(dict(commit=COMMIT, dirty=False, development=False)), encoding="utf-8")
            with patch.object(release_ci.subprocess, "run") as run, self.assertRaises((github.ReleaseError, OSError)):
                release_ci.publish_draft(self.api, TAG, github.REPOSITORY, root, notes)
        run.assert_not_called()

    def test_rehearsal_skips_paused_baseline_and_uses_it_for_the_repair_path(self):
        releases = [dict(tag_name=tag, draft=False, prerelease=False)
                    for tag in ("v0.1.46", "v0.1.47", "v0.1.48")]
        self.api.releases.return_value = releases
        target = Path("rehearsal-fixture")
        self.assertEqual(release_ci.previous_stable(self.api, TAG, excluded="v0.1.48"), releases[1])
        with patch.object(release_ci, "download_installer") as download:
            release_ci.repair_baseline(self.api, TAG, target, simulated="v0.1.48")
            download.assert_called_once_with(self.api, releases[2], target)
            with self.assertRaisesRegex(github.ReleaseError, "最新的稳定版"):
                release_ci.repair_baseline(self.api, TAG, target, simulated="v0.1.47")
        self.api.json.assert_not_called()


    def test_collect_requires_direct_patch_and_stages_only_after_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = SimpleNamespace(old=root / publisher.installer_name("v0.1.48"), dist=root / "dist",
                                   output=root / "assets", full_only=False, repair_old=None)
            updates = args.dist / f"updates-{TAG[1:]}"
            updates.mkdir(parents=True)
            index = updates / publisher.INDEX
            index.write_text('{"patches":[]}', encoding="utf-8")
            with patch.object(release_ci.subprocess, "run") as run:
                with self.assertRaisesRegex(github.ReleaseError, "直达补丁"):
                    release_ci.collect(TAG, args)
                run.assert_not_called()
                self.assertFalse(args.output.exists())
                index.write_text(json.dumps(dict(patches=[dict(base="0.1.48", target=TAG[1:], name=PATCH)])),
                                 encoding="utf-8")
                (updates / PATCH).write_bytes(b"delta")
                for name in (publisher.installer_name(TAG), publisher.installer_name(TAG) + ".sha256",
                             f"source-{TAG[1:]}.json"):
                    (args.dist / name).write_bytes(b"fixture")
                release_ci.collect(TAG, args)
                self.assertIn("--gpui", run.call_args.args[0])
                self.assertEqual(run.call_args.args[0][-2:], ["--patch", updates / PATCH])
                self.assertTrue((args.output / PATCH).is_file())


class GitHubTransportTests(unittest.TestCase):
    def test_annotated_tag_must_match_requested_tag_and_direct_commit(self):
        api = github.GitHub("fixture")
        ref = {"object": {"type": "tag", "sha": "b" * 40}}
        annotation = {"tag": TAG, "message": "release", "object": {"type": "commit", "sha": COMMIT}}
        with patch.object(api, "json", side_effect=[ref, annotation]):
            self.assertEqual(api.tag_commit(TAG), COMMIT)
        with patch.object(api, "json", side_effect=[ref, dict(annotation, tag="v0.1.48")]):
            with self.assertRaisesRegex(github.ReleaseError, "名称"):
                api.tag_commit(TAG)
        with patch.object(api, "json", return_value={"object": annotation["object"]}):
            with self.assertRaisesRegex(github.ReleaseError, "附注标签"):
                api.tag_commit(TAG)

    def test_307_to_asset_host_strips_authentication(self):
        def transport(request, timeout):
            if request.host == github.API:
                self.assertEqual(request.get_header("Authorization"), "Bearer fixture-token")
                raise urllib.error.HTTPError(request.full_url, 307, "Redirect",
                    {"Location": "https://release-assets.githubusercontent.com/fixture?sig=secret"}, io.BytesIO())
            self.assertIsNone(request.get_header("Authorization"))
            return Response(b"file")
        api = github.GitHub("fixture-token", opener=transport)
        with api.asset(10) as response:
            self.assertEqual(response.read(), b"file")

    def test_off_domain_redirect_is_blocked_without_second_request(self):
        opener = Mock(side_effect=urllib.error.HTTPError("https://api.github.com", 307, "Redirect",
                      {"Location": "https://example.invalid/secret"}, io.BytesIO()))
        api = github.GitHub("fixture-token", opener=opener)
        with self.assertRaisesRegex(github.ReleaseError, "跳转目标无效"):
            api.asset(10)
        opener.assert_called_once()

    @patch.dict(os.environ, {"GH_TOKEN": "fixture-test-token"})
    def test_credential_prefers_environment(self):
        with patch.object(github.subprocess, "run") as run:
            self.assertEqual(github.credential(), "fixture-test-token")
        run.assert_not_called()

    @patch.dict(os.environ, {"GH_TOKEN": "", "GITHUB_TOKEN": ""})
    def test_credential_helper_password_only(self):
        result = SimpleNamespace(returncode=0, stdout="username=fixture\npassword=fixture-helper-token\n")
        with patch.object(github.subprocess, "run", return_value=result) as run:
            self.assertEqual(github.credential(), "fixture-helper-token")
        self.assertTrue(run.call_args.kwargs["capture_output"])


class InstallerGateTests(unittest.TestCase):
    def test_build_rejects_wrong_node_rust_and_signing_before_packaging(self):
        shell = shutil.which("pwsh") or shutil.which("powershell.exe")
        self.assertIsNotNone(shell)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tools").mkdir()
            (root / "packaging/tauri").mkdir(parents=True)
            (root / "packaging/windows").mkdir()
            shutil.copy2(ROOT / "packaging/windows/build.ps1", root / "packaging/windows/build.ps1")
            for name in ("tools/release_source.py", "packaging/tauri/version.py"):
                (root / name).write_text("# release preflight fixture\n", encoding="utf-8")
            (root / ".node-version").write_text("22.23.3", encoding="utf-8")
            (root / ".python-version").write_text(".".join(map(str, sys.version_info[:3])), encoding="utf-8")
            (root / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.99.1"\n', encoding="utf-8")
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", root / ".venv"],
                           check=True, capture_output=True, timeout=45)
            env = {**os.environ, "TOOLBOX_FIXTURE": str(root), "TOOLBOX_FIXTURE_PYTHON": sys.base_prefix,
                   "TOOLBOX_SIGN_COMMAND_JSON": "", "TOOLBOX_SIGN_CERT_THUMBPRINT": ""}
            script = r"""
function node.exe {
    $global:LASTEXITCODE = 0
    $env:TOOLBOX_FIXTURE_NODE
}
function rustc.exe {
    $global:LASTEXITCODE = 0
    "release: $env:TOOLBOX_FIXTURE_RUST"
    "host: x86_64-pc-windows-msvc"
}
$build = Join-Path $env:TOOLBOX_FIXTURE 'packaging/windows/build.ps1'
& $build -DevelopmentBuild -PythonRoot $env:TOOLBOX_FIXTURE_PYTHON -CertificateThumbprint bad
"""
            for node, rust, message in (
                ("v0.0.0", "1.99.1", "Node.js runs"),
                ("v22.23.3", "0.0.0", "Rust runs"),
                ("v22.23.3", "1.99.1", "Invalid signing certificate thumbprint"),
            ):
                with self.subTest(message=message):
                    result = subprocess.run(
                        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                        env={**env, "TOOLBOX_FIXTURE_NODE": node, "TOOLBOX_FIXTURE_RUST": rust},
                        capture_output=True, timeout=45,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, (result.stderr + result.stdout).decode(errors="replace"))
                    self.assertFalse((root / "dist").exists())

    def test_hash_pinned_uv_requirement_remains_a_version(self):
        spec = importlib.util.spec_from_file_location(
            "windows_payload_for_release", ROOT / "packaging/windows/prepare_payload.py")
        payload = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(payload)
        requirements = ROOT / "packaging/windows/build-requirements.txt"
        pin, digest = requirements.read_text(encoding="utf-8").splitlines()[-1].split()
        self.assertRegex(digest, r"^--hash=sha256:[0-9a-f]{64}$")
        self.assertEqual(payload.pinned_uv_version(requirements), pin.removeprefix("uv=="))

    def test_inventory_reports_stale_missing_and_changed_entries(self):
        with self.assertRaisesRegex(RuntimeError, "残留 1，缺失 1，内容不同 1"):
            accept_installer.require_inventory({"stale": 1, "same-name": 3},
                                               {"missing": 2, "same-name": 4}, "覆盖升级")
        accept_installer.require_inventory({"same": 1}, {"same": 1}, "覆盖升级")

    def test_installer_smoke_uses_the_requested_host(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(subprocess, "run") as run:
            installation = Path(directory)
            executable = installation / "electricity-toolbox.exe"
            with self.assertRaisesRegex(RuntimeError, "缺少 GPUI 主程序"):
                accept_installer.smoke_installation(installation, gpui=True)
            run.assert_not_called()

            executable.touch()
            smoke = accept_installer.ROOT / "tools/smoke_windows_payload.py"
            command = [sys.executable, smoke, installation / "payload"]
            accept_installer.smoke_installation(installation, gpui=True)
            run.assert_called_once_with(command + ["--gpui-exe", executable], check=True, timeout=600)

            run.reset_mock()
            accept_installer.smoke_installation(installation, gpui=False)
            run.assert_called_once_with(command, check=True, timeout=600)

    def test_real_nsis_preinstall_removes_payload_and_preserves_user_files(self):
        nsis = Path(os.environ.get("TOOLBOX_MAKENSIS") or Path(os.environ["LOCALAPPDATA"]) / "tauri/NSIS/makensis.exe")
        if not nsis.is_file():
            self.skipTest("Tauri NSIS is not cached")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            iconfig = json.loads((ROOT / "desktop/src-tauri/tauri.windows.conf.json").read_text(encoding="utf-8"))
            hook = ROOT / "desktop/src-tauri" / iconfig["bundle"]["windows"]["nsis"]["installerHooks"]
            exe = root / "fixture.exe"
            script = root / "fixture.nsi"
            script.write_text(f'Unicode true\nRequestExecutionLevel user\nSilentInstall silent\n'
                              f'!include "{hook}"\nOutFile "{exe}"\nSection\n'
                              'SetOutPath "$INSTDIR"\n!insertmacro NSIS_HOOK_PREINSTALL\n'
                              'SetOutPath "$INSTDIR\\payload"\nSectionEnd\n', encoding="utf-8-sig")
            compile_result = subprocess.run([nsis, script], capture_output=True, timeout=30)
            self.assertEqual(compile_result.returncode, 0, compile_result.stdout.decode(errors="replace"))
            target = root / "install with spaces"
            nested = target / "payload" / "obsolete"
            nested.mkdir(parents=True)
            (nested / "old.txt").write_text("stale", encoding="utf-8")
            user = target / "user.txt"
            user.write_text("preserved", encoding="utf-8")
            command = subprocess.list2cmdline([str(exe), "/S"]) + f" /D={target}"
            subprocess.run(command, check=True, timeout=30)
            self.assertEqual(list((target / "payload").iterdir()), [])
            self.assertEqual(user.read_text(encoding="utf-8"), "preserved")
            with tempfile.TemporaryDirectory() as user_dir:
                important = Path(user_dir) / "user.txt"
                important.write_text("keep", encoding="utf-8")
                junction = target / "payload" / "link"
                subprocess.run(["cmd.exe", "/c", "mklink", "/J", junction, user_dir],
                               check=True, capture_output=True)
                try:
                    self.assertNotEqual(subprocess.run(command, timeout=30).returncode, 0)
                    self.assertEqual(important.read_text(encoding="utf-8"), "keep")
                finally:
                    junction.rmdir()

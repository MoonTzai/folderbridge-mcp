from __future__ import annotations

import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class RepositoryHygieneTests(unittest.TestCase):
    def test_public_docs_match_workspace_limit_and_external_comfyui_contract(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        readme_zh = (ROOT / "README.zh-CN.md").read_text(encoding="utf-8")
        security = (ROOT / "docs" / "security-model.md").read_text(encoding="utf-8")

        self.assertIn("lists beyond sixteen entries", readme)
        self.assertIn("超过 16 项", readme_zh)
        self.assertIn("最多接受 16 个", security)
        self.assertIn("ComfyUI is a reference **external hot-load Extension**", readme)
        self.assertIn("ComfyUI 现在是标准的**外源热加载 Extension**", readme_zh)
        self.assertNotIn("ComfyUI is the first bundled extension", readme)
        self.assertNotIn("ComfyUI 是第一个 bundled extension", readme_zh)

    def test_public_private_repository_boundaries_are_explicit(self) -> None:
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        contributing = (ROOT / ".github" / "CONTRIBUTING.md").read_text(encoding="utf-8")
        extension_readme = (ROOT / "Plugins" / "extensions" / "README.md").read_text(encoding="utf-8")
        skill_readme = (ROOT / "Plugins" / "skill-packs" / "README.md").read_text(encoding="utf-8")

        self.assertIn("/local-private/", gitignore)
        self.assertIn("/Plugins/extensions/debate-judge-adapter/", gitignore)
        self.assertIn("/Plugins/skill-packs/folderbridge-discipline/", gitignore)
        self.assertIn("local-only/private", contributing)
        self.assertIn("local-private/", contributing)
        self.assertIn("optional **public** external extensions", extension_readme)
        self.assertIn("local-private/", extension_readme)
        self.assertIn("public, optional, non-bundled Skill Pack source", skill_readme)
        self.assertIn("local-private/skill-packs/", skill_readme)

    def test_release_facing_public_source_has_no_machine_paths_or_live_secret_material(self) -> None:
        text_suffixes = {".json", ".md", ".ps1", ".py", ".pyw", ".toml", ".txt", ".xml", ".yml", ".yaml"}
        public_files = [
            ROOT / "README.md",
            ROOT / "README.zh-CN.md",
            ROOT / "pyproject.toml",
            ROOT / "folderbridge_launcher.py",
            ROOT / "docs" / "CHANGELOG.md",
            ROOT / "docs" / "client-compatibility-research.md",
            ROOT / "docs" / "extensions.md",
            ROOT / "docs" / "flight-recorder.md",
            ROOT / "docs" / "security-model.md",
        ]
        public_roots = [
            ROOT / ".github",
            ROOT / "extensions",
            ROOT / "folderbridge_mcp",
            ROOT / "packaging",
            ROOT / "scripts",
            ROOT / "skill_packs" / "matt-pocock-engineering",
        ]
        public_plugin_ids = (
            "blender-toolkit",
            "chatgpt-web-llm-adapter",
            "comfyui",
            "download-toolkit",
            "ffmpeg-toolkit",
            "ftp-toolkit",
            "godot-ai",
            "git-publisher",
            "gpt-sovits-local",
            "pdf-toolkit",
            "storyboard-chatgpt-web",
            "windows-capture-toolkit",
        )
        public_roots.extend(ROOT / "Plugins" / "extensions" / plugin_id for plugin_id in public_plugin_ids)
        public_files.extend(
            [
                ROOT / "Plugins" / "skill-packs" / "README.md",
                ROOT / "Plugins" / "skill-packs" / "install-video-storyboard-production.ps1",
            ]
        )
        public_roots.append(ROOT / "Plugins" / "skill-packs" / "video-storyboard-production")
        for root in public_roots:
            if not root.exists():
                continue
            public_files.extend(
                path
                for path in root.rglob("*")
                if path.is_file() and path.suffix.lower() in text_suffixes
            )

        machine_path_patterns = (
            re.compile(r"(?i)\b[A-Z]:\\Users\\(?!<)[^\\\r\n]+"),
            re.compile(r"(?i)\b[A-Z]:\\Claude\\Project(?:\\|$)"),
            re.compile(r"(?i)\b[A-Z]:\\MiniMax(?:\\|$)"),
        )
        secret_patterns = (
            re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
            re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
            re.compile(r"\bsk-(?:proj|svcacct)-[A-Za-z0-9_-]{20,}\b"),
            re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
        )
        for path in public_files:
            with self.subTest(path=str(path.relative_to(ROOT))):
                text = path.read_text(encoding="utf-8")
                for pattern in (*machine_path_patterns, *secret_patterns):
                    self.assertIsNone(pattern.search(text), f"public source contains sensitive material: {path}")

    def test_public_external_plugins_use_the_public_folderbridge_python_helpers(self) -> None:
        public_plugins = (
            "chatgpt-web-llm-adapter",
            "comfyui",
            "download-toolkit",
            "ffmpeg-toolkit",
            "ftp-toolkit",
            "godot-ai",
            "git-publisher",
            "gpt-sovits-local",
            "pdf-toolkit",
            "storyboard-chatgpt-web",
            "windows-capture-toolkit",
        )
        legacy_process_fallback = {
            "ffmpeg-toolkit",
            "ftp-toolkit",
            "gpt-sovits-local",
        }
        for plugin_id in public_plugins:
            with self.subTest(plugin_id=plugin_id):
                plugin_root = ROOT / "Plugins" / "extensions" / plugin_id
                combined = "\n".join(
                    source_path.read_text(encoding="utf-8")
                    for source_path in plugin_root.glob("*.py")
                )
                self.assertNotIn("from folderbridge_mcp.security import", combined)
                if plugin_id in legacy_process_fallback:
                    self.assertIn("from folderbridge_mcp.extension_api import owned_process_group_kwargs, terminate_owned_process_tree", combined)
                    self.assertEqual(combined.count("from folderbridge_mcp.process_control import owned_process_group_kwargs, terminate_owned_process_tree"), 1)
                    self.assertIn("FolderBridge 0.8.21 compatibility before the public process-helper re-export", combined)
                else:
                    self.assertNotIn("from folderbridge_mcp.process_control import", combined)

    def test_published_external_extension_table_matches_manifest_versions(self) -> None:
        published = {
            "blender-toolkit": ("0.1.2", "test_external_blender_toolkit.py"),
            "chatgpt-web-llm-adapter": ("0.3.2", "test_external_chatgpt_web_llm_adapter.py"),
            "comfyui": ("1.6.0", "test_external_comfyui.py"),
            "download-toolkit": ("0.1.1", "test_external_download_toolkit.py"),
            "exe-packager-toolkit": ("0.1.1", "test_external_exe_packager_toolkit.py"),
            "ffmpeg-toolkit": ("0.1.2", "test_external_ffmpeg_toolkit.py"),
            "ftp-toolkit": ("0.2.1", "test_external_ftp_toolkit.py"),
            "godot-ai": ("0.1.0", "test_external_godot_ai.py"),
            "git-publisher": ("1.6.3", "test_git_publisher_extension.py"),
            "gpt-sovits-local": ("0.2.2", "test_external_gpt_sovits.py"),
            "offline-asr-toolkit": ("0.1.0", "test_a0_offline_asr_toolkit.py"),
            "pdf-toolkit": ("0.6.0", "test_pdf_toolkit_v06.py"),
            "remotion-toolkit": ("0.1.2", "test_external_remotion_toolkit.py"),
            "storyboard-chatgpt-web": ("0.2.0", "test_external_storyboard_chatgpt_web.py"),
            "testonline-host": ("0.1.2", "test_external_testonline_host.py"),
            "windows-capture-toolkit": ("0.1.3", "test_windows_capture_toolkit_extension.py"),
        }
        readme = (ROOT / "Plugins" / "extensions" / "README.md").read_text(encoding="utf-8")
        for plugin_id, (expected_version, test_name) in published.items():
            with self.subTest(plugin_id=plugin_id):
                manifest = json.loads(
                    (ROOT / "Plugins" / "extensions" / plugin_id / "folderbridge-extension.json").read_text(encoding="utf-8")
                )
                self.assertEqual(manifest["version"], expected_version)
                self.assertIn(f"| `{plugin_id}` | {expected_version} |", readme)
                self.assertTrue((ROOT / "tests" / test_name).is_file())

    def test_windows_release_packages_all_public_external_extensions_and_excludes_judge(self) -> None:
        build = (ROOT / "scripts" / "build_windows.ps1").read_text(encoding="utf-8")
        workflow = (ROOT / ".github" / "workflows" / "release-windows.yml").read_text(encoding="utf-8")
        match = re.search(r"(?ms)^\$publicExternalExtensions\s*=\s*@\(\s*\n(.*?)^\s*\)\s*$", build)
        self.assertIsNotNone(match, "Public extension allowlist is missing")
        allowlist = match.group(1)
        expected = {
            "blender-toolkit",
            "chatgpt-web-llm-adapter",
            "comfyui",
            "download-toolkit",
            "exe-packager-toolkit",
            "ffmpeg-toolkit",
            "ftp-toolkit",
            "godot-ai",
            "git-publisher",
            "gpt-sovits-local",
            "offline-asr-toolkit",
            "pdf-toolkit",
            "remotion-toolkit",
            "storyboard-chatgpt-web",
            "testonline-host",
            "windows-capture-toolkit",
        }
        self.assertCountEqual(re.findall(r'"([^"\n]+)"', allowlist), expected)
        self.assertNotIn('"debate-judge-adapter"', allowlist)
        self.assertNotIn('"file-ops-toolkit"', allowlist)
        self.assertIn('$externalReleaseDir = Join-Path $releaseRootPath "external-extensions"', build)
        self.assertIn("-ReleaseRoot release", workflow)
        self.assertIn("release/external-extensions", workflow)
        self.assertIn("Compress-Archive", build)
        self.assertIn("$externalReleaseFileAllowlists", build)
        for extension_id in ("chatgpt-web-llm-adapter", "git-publisher", "storyboard-chatgpt-web", "windows-capture-toolkit"):
            self.assertIn(f'"{extension_id}" = @(', build)
        self.assertIn("Explicit Release ZIP member mismatch", build)
        self.assertNotIn('"HANDOFF-LLM-Bridge-OneClick-Plugin-UI-then-Cognitive-20260918.md"', build)
        self.assertNotIn('"CLOSURE-Standalone-0.2.1-JSON-Concurrency-20260918.md"', build)
        self.assertIn("FolderBridge-Plugin-$extensionId-v$version.zip", build)
        legacy_file_ops = ROOT / "Plugins" / "extensions" / "file-ops-toolkit"
        self.assertFalse((legacy_file_ops / "folderbridge-extension.json").exists())
        if legacy_file_ops.exists():
            self.assertEqual([path for path in legacy_file_ops.rglob("*") if path.is_file()], [])
        self.assertIn("if ($assets.Count -ne 32)", workflow)
        self.assertIn("if ($zips.Count -ne 16 -or $checksums.Count -ne 16)", workflow)
        self.assertIn("Expected 32 internal external Extension build artifacts (16 ZIP + 16 SHA256)", workflow)
        self.assertIn("if ($published.Count -ne 17)", workflow)
        self.assertIn("FolderBridge-Windows-x64.exe", workflow)
        self.assertIn("FolderBridge-Plugin-", workflow)
        self.assertIn("Id = 'chatgpt-web-llm-adapter'", workflow)
        self.assertIn("Id = 'git-publisher'", workflow)
        self.assertIn("Id = 'storyboard-chatgpt-web'", workflow)
        self.assertIn("Id = 'windows-capture-toolkit'", workflow)
        self.assertIn("if ($assetSpecs.Count -ne 17)", workflow)
        self.assertIn("if ($remoteNames.Count -ne 17)", workflow)
        self.assertIn("SHA sidecars must not enter GitHub Release assets", workflow)
        self.assertNotIn("gh release delete-asset", workflow)
        self.assertNotIn("Clean retired and checksum assets from existing GitHub Releases", workflow)
        self.assertIn("file-ops-toolkit", workflow)
        self.assertIn("release/external-extensions", workflow)
        self.assertIn("Private Debate Judge adapter must never be published", workflow)
        self.assertNotIn('"release/windows-x64/FolderBridge.exe.sha256"', workflow)

    def test_extension_authoring_guide_uses_only_public_python_abi(self) -> None:
        spec = (ROOT / "folderbridge_mcp" / "extension_spec.py").read_text(encoding="utf-8")
        self.assertIn("folderbridge_mcp.extension_api", spec)
        self.assertIn("不要 import 其它 FolderBridge 产品私有模块", spec)
        self.assertIn("不要直接 import `folderbridge_mcp` 的私有实现模块", spec)

    def test_git_publisher_docs_match_tracked_deletion_contract(self) -> None:
        publisher_readme = (ROOT / "Plugins" / "extensions" / "git-publisher" / "README.md").read_text(encoding="utf-8")
        extension_docs = (ROOT / "docs" / "extensions.md").read_text(encoding="utf-8")
        root_readme = (ROOT / "README.md").read_text(encoding="utf-8")
        root_readme_zh = (ROOT / "README.zh-CN.md").read_text(encoding="utf-8")

        for text in (publisher_readme, extension_docs):
            self.assertIn("tracked deletions", text)
            self.assertIn("--no-renames", text)
        self.assertIn("Git Publisher 1.6.2", root_readme)
        self.assertIn("Git Publisher 1.6.2", root_readme_zh)
        self.assertNotIn("compatibility-locked to FolderBridge", root_readme)
        self.assertNotIn("兼容锁定发布路径", root_readme_zh)
        self.assertIn("repo_path", publisher_readme)
        self.assertIn("repo_path", extension_docs)
        self.assertIn("nested Git repository", publisher_readme)


if __name__ == "__main__":
    unittest.main()

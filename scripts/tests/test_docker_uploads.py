"""Offline tests for Docker upload migration, image selection and split mounts."""
import io
from pathlib import Path
import runpy
import subprocess
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = (ROOT / "deploy/docker/deploy_witty.sh").read_text()
MIGRATE = runpy.run_path(str(ROOT / "docker/migrate_uploads.py"))["migrate"]


def legacy_archive(name, body):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        item = tarfile.TarInfo("file_upload/" + name)
        item.size = len(body)
        archive.addfile(item, io.BytesIO(body))
    stream.seek(0)
    return stream


class DockerUploadsTest(unittest.TestCase):
    def test_retry_and_conflict_preserve_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for _ in range(2):
                MIGRATE(legacy_archive("item.zip", b"original"), root)
            with self.assertRaisesRegex(ValueError, "Conflicting upload"):
                MIGRATE(legacy_archive("item.zip", b"other"), root)
            with self.assertRaises(ValueError):
                MIGRATE(legacy_archive("../escape.zip", b"other"), root)
            self.assertEqual(list(root.iterdir()), [root / "item.zip"])
            self.assertEqual((root / "item.zip").read_bytes(), b"original")

    def test_split_mounts(self):
        command = DEPLOY[DEPLOY.index("REPORT_UPLOAD_ARGS=()"):DEPLOY.index('# 3.6 启动容器')]
        for topology in ("split-local", "split-remote"):
            result = subprocess.check_output(
                ["bash", "-ec", command + '\necho "${REPORT_UPLOAD_ARGS[*]}"'],
                env={"TOPOLOGY": topology}, text=True,
            )
            if topology == "split-local":
                self.assertIn("witty-ub-report-logs:/var/witty-ub/report-logs:ro", result)
                self.assertIn("witty-ub-uploads:/var/witty-ub/latency/file/file_upload:ro", result)
            else:
                self.assertNotIn("witty-ub-uploads", result)
                self.assertNotIn("witty-ub-report-logs", result)
                self.assertIn("WITTY_REMOTE_UPLOADS=1", result)

    def test_compose_and_rpm_report_cache(self):
        compose = (ROOT / "docker-compose.yml").read_text()
        mount = "      - witty-ub-report-logs:/var/witty-ub/report-logs"
        self.assertEqual(compose.splitlines().count(mount), 2)
        self.assertIn(mount + ":ro", compose.splitlines())
        self.assertIn("    name: witty-ub-report-logs", compose.splitlines())
        rpm = (ROOT / "Dockerfile.rpm").read_text()
        for filename in ("report_cache", "task_handler", "deletion", "log_preprocessor"):
            self.assertIn(f"src/plugins/latency/task/{filename}.py", rpm)
        self.assertEqual(rpm.count("COPY --from=report-runtime / /"), 2)
        runtime = rpm.split("FROM scratch AS report-runtime", 1)[1].split("\nFROM ", 1)[0]
        for module in ("access/builtin_reports_cli", "services/builtin_reports", "services/report_import",
                       "services/fault_classifier"):
            self.assertIn(f"src/plugins/latency/{module}.py", runtime)
        self.assertIn("COPY witty_ub_diagnostician/skills/case-matching/assets/default_label_policy/ "
                      "/var/witty-ub/classifier-runtime/assets/default_label_policy/", runtime)
        self.assertIn("COPY data/builtin-reports/builtin-diagnostic-reports.zip "
                      "/usr/share/witty-ub/builtin-reports/reports.zip", runtime)
        for role in ("frontend", "all"):
            stage = rpm.split("FROM repo AS " + role + "\n", 1)[1].split("\nFROM ", 1)[0]
            self.assertLess(stage.index("COPY --from=experience-builder /var/witty-ub/witty_ub_diagnostician/"),
                            stage.index("RUN cmp /usr/share/witty-ub/expected-classifier-manifest.json "
                                        "/var/witty-ub/witty_ub_diagnostician/"))

    def test_cached_old_image_skipped_and_explicit_old_image_rejected(self):
        command = DEPLOY[DEPLOY.index("has_report_runtime()"):DEPLOY.index("# Step 2: 验证镜像")]
        harness = '''
LOCAL_ROLE_IMAGE=old
HARBOR_ROLE_IMAGE=new
log_ok() { :; }
log_info() { :; }
log_warn() { :; }
log_error() { :; }
docker() {
    case "$1" in
        image) return 0 ;;
        run) [[ "$*" == *" new /usr/local/bin/verify_report_runtime.sh --report-runtime-$VERSION $ROLE" ]] ;;
        *) exit 23 ;;
    esac
}
'''
        for role, version in (("frontend", "v2"), ("backend", "v3"), ("all", "v3")):
            for explicit in ("", "old"):
                proc = subprocess.run(
                    ["bash", "-ec", harness + command + '\ntest "$SELECTED_IMAGE" = new'],
                    env={"CUSTOM_IMAGE": explicit, "ROLE": role, "VERSION": version},
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 1 if explicit else 0, proc.stderr)

    def test_builtin_import_errors_reach_container_health_and_deployment(self):
        entry = (ROOT / "docker/entrypoint.sh").read_text()
        functions = entry[entry.index("import_builtin_reports()"):entry.index("wait_backend_ready()")]
        wait_loop = DEPLOY[DEPLOY.index("# 3.7 等待健康"):DEPLOY.index("# ---------- 逐链路")]
        harness = '''
ROLE=backend
CONTAINER_NAME=test
log_info() { echo "$*"; }
log_error() { echo "$*" >&2; }
log_ok() { echo "$*"; }
docker() {
    case "$1" in
        inspect) echo 'running|healthy' ;;
        exec) cat "$WITTY_DIR/.builtin-reports-status" ;;
        *) exit 23 ;;
    esac
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "latency/.venv/bin/python"
            fake.parent.mkdir(parents=True)
            fake.write_text('#!/bin/bash\necho detail\nexit "$CODE"\n')
            fake.chmod(0o755)
            seed = root / "seed.zip"
            status = root / ".builtin-reports-status"
            (root / "logs").mkdir()
            functions = functions.replace("/var/log/witty-ub", tmp + "/logs")
            for code in ("missing", "10", "11", "1", "0"):
                if code != "missing":
                    seed.write_bytes(b"new")
                env = dict(WITTY_DIR=tmp, WITTY_ROLE="backend", WITTY_BUILTIN_REPORT_ARCHIVE=str(seed),
                           WITTY_BUILTIN_REPORT_DIR=tmp, REPORT_SYNC_STATUS=str(status), CODE=code)
                result = subprocess.run(["bash", "-ec", functions + '\nsync_builtin_reports\nwait "$!"'],
                                        env=env, capture_output=True, text=True, timeout=5)
                deploy = subprocess.run(["bash", "-ec", harness + wait_loop], env=env,
                                        capture_output=True, text=True, timeout=5)
                if code == "0":
                    self.assertEqual(status.read_text().strip(), "ready")
                    self.assertEqual(deploy.returncode, 0, deploy.stderr)
                    continue
                check = subprocess.run(["bash", str(ROOT / "docker/healthcheck.sh")], env=env,
                                       capture_output=True, text=True, timeout=5)
                for proc in (result, check, deploy):
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("内置报告同步失败", proc.stderr)
                    self.assertIn("builtin_report_import.log", proc.stderr)
                self.assertNotIn("is healthy!", deploy.stdout)

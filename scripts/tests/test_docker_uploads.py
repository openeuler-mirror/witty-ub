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
ROLE=frontend
LOCAL_ROLE_IMAGE=old
HARBOR_ROLE_IMAGE=new
log_ok() { :; }
log_info() { :; }
log_warn() { :; }
log_error() { :; }
docker() {
    case "$1" in
        image) return 0 ;;
        run) [[ "$*" == *" new /usr/local/bin/verify_report_runtime.sh --report-runtime-v2 frontend" ]] ;;
        *) exit 23 ;;
    esac
}
'''
        for explicit in ("", "old"):
            proc = subprocess.run(
                ["bash", "-ec", harness + command + '\ntest "$SELECTED_IMAGE" = new'],
                env={"CUSTOM_IMAGE": explicit}, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 1 if explicit else 0, proc.stderr)

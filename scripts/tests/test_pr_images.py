"""Exercise the temporary registry boundary without network or a Docker daemon."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


WORKFLOWS = Path(__file__).parents[2] / ".github/workflows"


def job(workflow, name):
    return yaml.safe_load((WORKFLOWS / workflow).read_text())["jobs"][name]


class PullRequestImages(unittest.TestCase):
    def test_publisher_is_opt_in_and_does_not_run_pr_code(self):
        publish = job("ci.yml", "pr-image")
        self.assertEqual(publish["needs"], ["test", "docs", "images"])
        self.assertEqual(
            " ".join(publish["if"].split()),
            "github.event_name == 'pull_request' && github.base_ref == 'main' && "
            "github.event.pull_request.head.repo.full_name == github.repository && "
            "startsWith(github.head_ref, 'dev-image/')",
        )
        self.assertEqual(
            [s["uses"].split("@")[0] for s in publish["steps"] if "uses" in s],
            ["docker/setup-buildx-action", "docker/login-action"],
        )

    def test_expiry_limits_deletion_to_old_pr_tags(self):
        script = job("expire-pr-images.yml", "expire")["steps"][0]["run"]
        tag = "pr-42-" + "a" * 40 + "-100-1"
        versions = [
            {
                "id": i,
                "updated_at": ("2099" if i == 2 else "2020") + "-01-01T00:00:00Z",
                "metadata": {"container": {"tags": tags}},
            }
            for i, tags in enumerate(
                [[tag], [tag + "-arm64"], [tag], [], [tag, "latest"], ["v1.0.0"]]
            )
        ]
        mock = """
        gh() {
          if [[ "$2" == --paginate ]]; then
            echo "$VERSIONS"
          else
            echo "$@"
          fi
        }
        """
        with tempfile.TemporaryDirectory() as tmp:
            output = subprocess.check_output(
                ["bash", "-c", mock + script],
                env=dict(
                    os.environ,
                    RUNNER_TEMP=tmp,
                    GITHUB_REPOSITORY_OWNER="example",
                    VERSIONS=json.dumps([versions[:1], versions[1:]]),
                ),
                text=True,
            )
        self.assertEqual(
            output.splitlines(),
            [
                "api --method DELETE orgs/example/packages/container/"
                f"caipe-sandbox-portal-pr/versions/{i}"
                for i in [0, 1]
            ],
        )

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
            "github.event.repository.fork == false && "
            "github.event_name == 'pull_request' && github.base_ref == 'main' && "
            "github.event.pull_request.head.repo.full_name == github.repository && "
            "startsWith(github.head_ref, 'dev-image/')",
        )
        self.assertEqual(
            [s["uses"].split("@")[0] for s in publish["steps"] if "uses" in s],
            ["docker/setup-buildx-action", "docker/login-action"],
        )

    def test_expiry_limits_deletion_to_old_pr_tags(self):
        script = job("expire-pr-images.yml", "expire")["steps"][-1]["run"]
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


class WorkflowAuthorization(unittest.TestCase):
    def authorize(self, step, **overrides):
        # Exercise the actual inline guard with no network or GitHub credentials.
        mock = """
        gh() {
          [[ "$1" == api && "$2" == repos/example/sandbox/collaborators/*/permission &&
             "$3" == --jq && "$4" == .permission ]] || return 2
          case "$2" in
            */maintainer/*|*/admin2/*) echo admin ;;
            */contributor/*) echo write ;;
            *) return 1 ;;
          esac
        }
        """
        context = dict(
            GITHUB_ACTOR="maintainer",
            GITHUB_TRIGGERING_ACTOR="maintainer",
            GITHUB_REPOSITORY="example/sandbox",
            GITHUB_EVENT_NAME="workflow_dispatch",
            GITHUB_REF="refs/heads/main",
            GITHUB_REF_PROTECTED="true",
            IS_FORK="false",
        )
        return subprocess.run(
            ["bash", "-c", mock + step["run"]],
            env={**context, **overrides},
            capture_output=True,
        ).returncode == 0

    def test_publisher_authorizes_both_actors_even_on_single_job_reruns(self):
        guard = job("ci.yml", "pr-image")["steps"][0]
        self.assertNotIn("if", guard)
        for name in ("publish", "docs-deploy"):
            self.assertEqual(job("ci.yml", name)["steps"][0], guard)
        for name in ("test", "images", "docs"):
            manual = job("ci.yml", name)["steps"][0]
            self.assertEqual(manual["if"], "github.event_name == 'workflow_dispatch'")
            self.assertEqual(manual["run"], guard["run"])
        expiry = job("expire-pr-images.yml", "expire")
        cleanup = expiry["steps"][0]
        self.assertIn("github.ref_protected", expiry["if"])
        self.assertIn("github.event.repository.fork == false", expiry["if"])
        self.assertEqual(cleanup["if"], "github.event_name != 'schedule' || github.run_attempt != '1'")
        for step in (guard, cleanup):
            self.assertTrue(self.authorize(step))
            self.assertTrue(self.authorize(step, GITHUB_TRIGGERING_ACTOR="admin2"))
            for key in ("GITHUB_ACTOR", "GITHUB_TRIGGERING_ACTOR"):
                for actor in ("contributor", "unknown"):
                    with self.subTest(key=key, actor=actor):
                        self.assertFalse(self.authorize(step, **{key: actor}))

    def test_only_trusted_refs_can_publish(self):
        guard = job("ci.yml", "publish")["steps"][0]
        self.assertTrue(self.authorize(guard, GITHUB_EVENT_NAME="push", GITHUB_REF="refs/tags/v1.2.3"))
        self.assertFalse(self.authorize(guard, GITHUB_REF_PROTECTED="false"))
        self.assertFalse(self.authorize(guard, GITHUB_REF="refs/heads/feature"))
        self.assertFalse(self.authorize(guard, GITHUB_EVENT_NAME="pull_request_target"))
        self.assertFalse(self.authorize(guard, IS_FORK="true"))
        for ref, allowed in (("dev-image/topic", True), ("DEV-IMAGE/topic", False), ("other", False)):
            self.assertEqual(
                self.authorize(guard, GITHUB_EVENT_NAME="pull_request", GITHUB_HEAD_REF=ref),
                allowed,
            )

    def test_workflow_tokens_and_actions(self):
        for path in WORKFLOWS.glob("*.yml"):
            workflow = yaml.safe_load(path.read_text())
            self.assertNotIn("write", workflow["permissions"].values())
            for name, spec in workflow["jobs"].items():
                if "write" in spec.get("permissions", {}).values():
                    self.assertIn(name, {"publish", "pr-image", "docs-deploy", "expire"})
                for step in spec["steps"]:
                    if "uses" in step:
                        self.assertRegex(step["uses"], r"@[a-f0-9]{40}$")
                        if step["uses"].startswith("actions/checkout@"):
                            self.assertIs(step["with"]["persist-credentials"], False)

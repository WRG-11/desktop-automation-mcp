"""A job that can sign (``id-token: write``) must not run shell steps.

Whatever such a job installs or builds can ask for the signing token. Build in a
job without it and hand the files over as an artifact.
"""

import re
import unittest
from pathlib import Path

WORKFLOWS = sorted(
    (Path(__file__).resolve().parents[1] / ".github" / "workflows").glob("*.y*ml")
)


def jobs(text):
    """Yield ``(name, block)`` for each job of a workflow."""
    body = text.partition("\njobs:\n")[2]
    parts = re.split(r"(?m)^  ([A-Za-z0-9_-]+):[ \t]*$", body)
    yield from zip(parts[1::2], parts[2::2])


def can_sign(block):
    return re.search(r"(?m)^\s+id-token:\s*write\b", block) is not None


def runs_shell(block):
    return re.search(r"(?m)^\s+(- )?run:", block) is not None


class WorkflowSigningJobTests(unittest.TestCase):
    def test_job_splitter_tells_the_two_kinds_apart(self):
        sample = "\n".join(
            [
                "name: x",
                "jobs:",
                "  build:",
                "    steps:",
                "      - run: pip install build",
                "  sign:",
                "    permissions:",
                "      id-token: write  # OIDC",
                "    steps:",
                "      - uses: actions/attest@sha",
            ]
        )
        found = {
            name: (can_sign(block), runs_shell(block)) for name, block in jobs(sample)
        }
        assert found == {"build": (False, True), "sign": (True, False)}

    def test_no_signing_job_runs_shell_steps(self):
        signing = [
            (path.name, name, block)
            for path in WORKFLOWS
            for name, block in jobs(path.read_text(encoding="utf-8"))
            if can_sign(block)
        ]
        assert signing, "no signing job found: the check would pass without measuring"
        assert [
            (path, name) for path, name, block in signing if runs_shell(block)
        ] == []

    def test_release_attests_what_the_build_job_uploaded(self):
        release = next(p for p in WORKFLOWS if p.name == "release-provenance.yml")
        blocks = dict(jobs(release.read_text(encoding="utf-8")))
        name = re.search(
            r"upload-artifact@.*\n\s+with:\n\s+name: (.+)", blocks["build"]
        ).group(1)
        attest = blocks["attest"]
        assert re.search(r"(?m)^    needs: build$", attest)
        assert (
            re.search(r"download-artifact@.*\n\s+with:\n\s+name: (.+)", attest).group(1)
            == name
        )
        assert "path: dist/" in attest and 'subject-path: "dist/*"' in attest

    def test_release_installs_only_pinned_tools(self):
        release = next(p for p in WORKFLOWS if p.name == "release-provenance.yml")
        installs = re.findall(
            r"pip install ([^\n]+)", release.read_text(encoding="utf-8")
        )
        assert installs, "no install line found: the check would pass without measuring"
        loose = [
            w
            for line in installs
            for w in line.split()
            if not w.startswith("-") and "==" not in w
        ]
        assert loose == []


if __name__ == "__main__":
    unittest.main()

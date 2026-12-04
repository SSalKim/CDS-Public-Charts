"""Keep publication on GitHub and discover an idle dedicated compute helper."""
import argparse
import json
import os
from urllib.request import Request, urlopen


def choose(payload, vtg_payload=None):
    if vtg_payload is not None:
        for runner in vtg_payload.get("runners", []):
            labels = {str(label.get("name", "")).lower() for label in runner.get("labels", [])}
            if runner.get("busy") and "cds-vtg" in labels:
                return "ubuntu-24.04"
    for runner in payload.get("runners", []):
        labels = {str(label.get("name", "")).lower() for label in runner.get("labels", [])}
        if runner.get("status") == "online" and not runner.get("busy", True) and "linux" in labels:
            if "cds-public-charts" in labels:
                return ["self-hosted", "linux", "cds-public-charts"]
            if "cds-vtg" in labels:
                return ["self-hosted", "linux", "cds-vtg"]
    return "ubuntu-24.04"


def helper_runner(mode, laptop, env):
    """Pick the compute helper that joins this coordinator, or None.

    An idle laptop is used while dual compute is on. Otherwise a GitHub-hosted helper joins when it
    is enabled and a GitHub App token is configured: the default Actions token allows 1,000 API
    requests per hour per repository, too few for a helper that is polled for a whole run.
    """
    if mode != "auto":
        return None
    if laptop and env.get("DUAL_COMPUTE_ENABLED") == "true":
        return "laptop"
    if env.get("HOSTED_HELPER_ENABLED") == "true" and env.get("HELPER_APP_CONFIGURED") == "true":
        return "github-hosted"
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("auto", "github-hosted"), default="auto")
    args = parser.parse_args()
    result = "ubuntu-24.04"
    if args.mode == "auto":
        repository = os.environ.get("GITHUB_REPOSITORY", "")
        token = os.environ.get("GH_TOKEN", "")
        if repository and token:
            try:
                def runners(repo):
                    request = Request(f"https://api.github.com/repos/{repo}/actions/runners?per_page=100",
                                      headers={"Authorization": "Bearer " + token,
                                               "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
                    with urlopen(request, timeout=20) as response:
                        return json.load(response)
                result = choose(runners(repository), runners("SSalKim/CDS"))
            except Exception as exception:
                print("Runner status unavailable; using GitHub-hosted.", type(exception).__name__, getattr(exception, "code", None))
    helper = isinstance(result,list) and "cds-public-charts" in result
    runner = helper_runner(args.mode, helper, os.environ)
    print("GitHub coordinator; laptop helper:", json.dumps(result) if helper else "unavailable",
          "; selected helper:", runner or "none")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as stream:
            stream.write('labels="ubuntu-24.04"\n')
            stream.write("helper="+str(helper).lower()+"\n")
    if os.environ.get("GITHUB_ENV"):
        with open(os.environ["GITHUB_ENV"],"a",encoding="utf-8") as stream:
            stream.write("HELPER_AVAILABLE="+str(runner is not None).lower()+"\n")
            stream.write("HELPER_RUNNER="+(runner or "none")+"\n")


if __name__ == "__main__":
    main()

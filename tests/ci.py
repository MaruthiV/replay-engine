import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    with tempfile.TemporaryDirectory(prefix="market-replay-ci-") as temporary:
        for configuration, sanitizers in (("Release","OFF"),("Debug","ON")):
            build = Path(temporary)/configuration
            subprocess.run(["cmake", "-S", ROOT, "-B", build, f"-DCMAKE_BUILD_TYPE={configuration}",
                            f"-DREPLAY_SANITIZERS={sanitizers}"], check=True)
            subprocess.run(["cmake", "--build", build, "--parallel", "4"], check=True)
            subprocess.run(["ctest", "--test-dir", build, "--output-on-failure"], check=True)


if __name__ == "__main__":
    main()

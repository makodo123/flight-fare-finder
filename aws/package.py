"""Build one deployable zip per Lambda in aws/dist (handler: index.handler).

    python aws/package.py
"""

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FUNCTIONS = {
    "subscriptions/list": ("ecpay", "session"),
    "subscriptions/save": ("ecpay", "session"),
    "cancel_subscription": ("ecpay", "session"),
    "ecpay_return": ("ecpay",),
    "ecpay_period": ("ecpay",),
    "ecpay_result": ("ecpay",),
    "parser": (),
    "parser_wrapper": (),
    "notification": (),
    "status_notification": (),
}


def build(target=ROOT / "dist"):
    target.mkdir(exist_ok=True)
    archives = {}
    for function, packages in FUNCTIONS.items():
        archive = target / f"{function.replace('/', '_')}.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
            output.write(ROOT / function / "index.py", "index.py")
            for package in packages:
                for source in sorted((ROOT / package).glob("*.py")):
                    output.write(source, f"{package}/{source.name}")
        archives[function] = archive
    return archives


if __name__ == "__main__":
    for path in build().values():
        print(path.relative_to(ROOT.parent))

import json
import sys


def main() -> None:
    try:
        from vestigare.cli.app import cli
    except (ImportError, OSError):
        if next((arg for arg in sys.argv[1:] if not arg.startswith("-")), None) != "doctor":
            raise
        from vestigare.investigations.diagnostics import local_checks

        checks = local_checks()
        missing = [name for name, ok in checks["dependencies"].items() if not ok]
        if not missing:
            raise
        print(json.dumps(checks) if "--json" in sys.argv else "Missing required dependencies: " + ", ".join(missing))
        raise SystemExit(1) from None
    cli()


if __name__ == "__main__":
    main()

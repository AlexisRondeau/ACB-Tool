from pathlib import Path

from . import acbca, schwab

PARSERS = {"schwab-brokerage": schwab.parse_brokerage, "schwab-eac": schwab.parse_eac,
           "adjustedcostbase.ca": acbca.parse}


def detect(path: Path) -> str | None:
    if acbca.detect(path):
        return "adjustedcostbase.ca"
    return schwab.detect(path)


def parse(path: Path):
    fmt = detect(path)
    if not fmt:
        raise ValueError(f"{path.name}: unrecognized file format (supported: {', '.join(PARSERS)})")
    txns, warnings = PARSERS[fmt](path)
    return fmt, txns, warnings

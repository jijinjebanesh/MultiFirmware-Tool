def chip_to_esptool(chipsets: list, override: str = "") -> str:
    if override:
        return override.lower().replace("-", "").replace("_", "")
    if not chipsets:
        return "auto"
    c = chipsets[0].lower().replace("-", "").replace("_", "")
    mapping = {
        "esp32s3": "esp32s3",
        "esp32h2": "esp32h2",
        "esp32c2": "esp32c2",
        "esp32c3": "esp32c3",
        "esp32c6": "esp32c6",
        "esp32": "esp32",
        "ch591": "ch591",
        "ch592": "ch592",
        "ch572": "ch572",
    }
    return mapping.get(c, "auto")


def chip_color(chip: str) -> str:
    c = chip.lower().replace("-", "").replace("_", "")
    if "esp32s3" in c:
        return "medium_purple1"
    if "esp32h2" in c:
        return "cyan1"
    if "esp32c" in c:
        return "red3"
    if "esp32" in c:
        return "green3"
    if "ch5" in c:
        return "gold1"
    return "grey62"


def is_ch_chip(chip: str) -> bool:
    return chip.lower().replace("-", "").replace("_", "").startswith("ch")

import re


def parse_toml(text: str) -> dict:
    result = {}
    section = None
    sub = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        sm = re.match(r"^\[([^\]]+)\]$", line)
        if sm:
            key = sm.group(1)
            if "." in key:
                p, s = key.split(".", 1)
                result.setdefault(p, {}).setdefault(s, {})
                section, sub = p, s
            else:
                result.setdefault(key, {})
                section, sub = key, None
            continue
        if not section:
            continue
        ei = line.find("=")
        if ei == -1:
            continue
        rk = line[:ei].strip()
        rv = line[ei + 1 :].strip()
        ci = rv.find(" #")
        if ci != -1:
            rv = rv[:ci].strip()
        if rv.startswith("["):
            val = [s.strip().strip('"') for s in rv[1:-1].split(",") if s.strip()]
        elif rv.startswith('"'):
            val = rv[1:-1]
        elif rv.replace(".", "").isdigit():
            val = float(rv) if "." in rv else int(rv)
        else:
            val = rv
        if sub:
            result[section].setdefault(sub, {})
            target = result[section][sub]
        else:
            target = result[section]
        if rk.startswith("image."):
            imgkey = rk[6:].strip('"')
            target.setdefault("image", {})[imgkey] = val
        elif rk == "image":
            target.setdefault("image", {})[""] = val
        else:
            target[rk.strip('"')] = val
    return result


def build_apps(config: dict, base_url: str) -> list:
    skip = {"esp_toml_version", "firmware_images_url", "supported_apps"}
    apps = []
    for name, data in config.items():
        if name in skip:
            continue
        images_raw = data.get("image", {})
        chipsets = data.get("chipsets", [])
        if isinstance(chipsets, str):
            chipsets = [chipsets]
        images = [
            {"key": k or "DEFAULT", "path": v, "url": base_url.rstrip("/") + "/" + v}
            for k, v in images_raw.items()
            if isinstance(v, str) and v.strip()
        ]
        if images:
            apps.append({"name": name, "chipsets": chipsets, "images": images})
    return apps

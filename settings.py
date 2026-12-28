"""Grava configurações no .env sem mexer nas outras linhas nem nos comentários."""
import os
import re


def _format(value):
    value = str(value)
    if re.fullmatch(r'[\w./:@-]*', value):
        return value
    return "'" + value.replace('\\', '\\\\').replace("'", "\\'") + "'"


def save_env(path, values):
    """Atualiza ou acrescenta cada chave no arquivo e no ambiente do programa."""
    text = ''
    if os.path.exists(path):
        with open(path, encoding='utf-8-sig', newline='') as f:
            text = f.read()
    newline = '\r\n' if '\r\n' in text or not text else '\n'
    lines = text.splitlines()
    for key, value in values.items():
        pattern = re.compile(rf"""^\s*{re.escape(key)}\s*=\s*(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|.*?)(\s+\#.*)?$""")
        found = False
        for i, line in enumerate(lines):
            match = pattern.match(line)
            if match:
                lines[i] = f"{key}={_format(value)}{match[1] or ''}"
                found = True
        if not found:
            lines.append(f"{key}={_format(value)}")
        os.environ[key] = str(value)
    temporary = path + '.tmp'
    with open(temporary, 'w', encoding='utf-8', newline='') as f:
        f.write(newline.join(lines) + newline)
    os.replace(temporary, path)

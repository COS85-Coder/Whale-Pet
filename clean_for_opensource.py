#!/usr/bin/env python3
"""在开源发布前备份并清理当前目录中的私人数据。"""

from pathlib import Path
import shutil
import sys


ENV_PLACEHOLDERS = {
    "API_KEY": "YOUR_API_KEY_HERE",
    "TOKEN": "YOUR_TOKEN_HERE",
    "SECRET": "YOUR_SECRET_HERE",
    "PASSWORD": "YOUR_PASSWORD_HERE",
    "PRIVATE_KEY": "YOUR_PRIVATE_KEY_HERE",
}

SENSITIVE_HINTS = ("API_KEY", "TOKEN", "SECRET", "PASSWORD", "PRIVATE_KEY")


def placeholder_for(key: str) -> str:
    """根据变量名选择占位符。"""
    upper_key = key.upper()
    for hint, placeholder in ENV_PLACEHOLDERS.items():
        if hint in upper_key:
            return placeholder
    return "YOUR_SECRET_HERE"


def clean_env(path: Path, completed: list[str]) -> None:
    backup = path.with_name(".env.backup")
    shutil.copy2(path, backup)

    # 保留非敏感配置、注释和原有换行，只替换敏感变量的值。
    text = path.read_text(encoding="utf-8")
    cleaned_lines = []

    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            cleaned_lines.append(line)
            continue

        key, remainder = line.split("=", 1)
        key_name = key.strip()

        if any(hint in key_name.upper() for hint in SENSITIVE_HINTS):
            newline = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            cleaned_lines.append(f"{key}={placeholder_for(key_name)}{newline}")
        else:
            cleaned_lines.append(line)

    path.write_text("".join(cleaned_lines), encoding="utf-8")
    completed.extend([str(backup), str(path)])


def reset_persona(path: Path, completed: list[str]) -> None:
    backup = path.with_name("PERSONA_LOAD.backup.txt")
    shutil.copy2(path, backup)
    path.write_text("你是一个可爱的桌面宠物。\n", encoding="utf-8")
    completed.extend([str(backup), str(path)])


def backup_database(path: Path, completed: list[str]) -> None:
    backup = path.with_name("pet_state.db.backup")
    if backup.exists():
        raise FileExistsError(f"备份文件已存在，为避免覆盖而停止：{backup}")
    path.rename(backup)
    completed.append(str(backup))


def main() -> int:
    cwd = Path.cwd()
    completed: list[str] = []
    errors: list[str] = []

    actions = [
        (cwd / ".env", clean_env),
        (cwd / "PERSONA_LOAD.txt", reset_persona),
        (cwd / "pet_state.db", backup_database),
    ]

    for path, action in actions:
        if not path.exists():
            continue
        try:
            action(path, completed)
        except (OSError, UnicodeError) as exc:
            errors.append(f"{path.name}: {exc}")

    print("已备份或重置的文件：")
    if completed:
        for filename in completed:
            print(f"  - {filename}")
    else:
        print("  （没有文件需要处理）")

    if errors:
        print("\n处理失败：", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
import os
import sys
import fnmatch
from pathlib import Path

SEPARATOR = "\n-----\n\n"
IGNORE_FILENAME = "fichier_a_ignorer.txt"
SAFE_SUFFIXES = {".py", ".md", ".txt", ".toml", ".ini", ".cfg", ".json",
                 ".yaml", ".yml", ".html", ".css", ".js", ".jsx", ".ts",
                 ".tsx", ".bat", ".sh", ".sql"}
BLOCKED_DIRS = {".git", ".venv", "venv", "env", "node_modules", "__pycache__",
                "backups", "backup", "logs", "log", "dist", "build", ".next"}


def safe_file(path):
    name = path.name.lower()
    if any(part.lower() in BLOCKED_DIRS for part in path.parts):
        return False
    if (name.startswith((".env", "merged_code", "secret", "credential")) or
            any(part in name for part in ("secret", "credential", "backup", ".sqlite", ".db", ".log")) or
            path.suffix.lower() not in SAFE_SUFFIXES):
        return False
    try:
        content = path.read_bytes()
        if b"\x00" in content:
            return False
        content.decode("utf-8")
        return True
    except (OSError, UnicodeDecodeError):
        return False

def load_ignore_patterns(base_path):
    """Charge les règles de exclusion depuis fichier_a_ignorer.txt."""
    patterns = [".git", IGNORE_FILENAME] # Toujours ignorer .git et le fichier de config lui-même
    ignore_path = base_path / IGNORE_FILENAME

    if ignore_path.is_file():
        with open(ignore_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                # Ignorer lignes vides et commentaires
                if line and not line.startswith("#"):
                    if line.endswith("/"):
                        line = line[:-1]
                    patterns.append(line)
    else:
        print(f"Attention : {IGNORE_FILENAME} non trouvé. Utilisation des patterns par défaut.")
    
    return patterns

def is_ignored(name, patterns):
    """Vérifie si un fichier ou dossier correspond à un pattern d'ignorance."""
    for pattern in patterns:
        if fnmatch.fnmatch(name, pattern):
            return True
    return False

def collect_code_files(path):
    files = []
    patterns = load_ignore_patterns(path if path.is_dir() else path.parent)

    if path.is_file():
        if not is_ignored(path.name, patterns) and safe_file(path):
            files.append(path)
    elif path.is_dir():
        for root, dirs, filenames in os.walk(path):
            # Filtrer les dossiers en place pour éviter d'entrer dedans (gain de temps)
            dirs[:] = [d for d in dirs if not is_ignored(d, patterns) and d.lower() not in BLOCKED_DIRS]

            for f in filenames:
                if not is_ignored(f, patterns):
                    file_path = Path(root) / f
                    if safe_file(file_path):
                        files.append(file_path)
    return files

def main():
    if len(sys.argv) != 2:
        print('Usage: python script.py "chemin_du_projet"')
        sys.exit(1)

    input_path = Path(sys.argv[1]).resolve()
    pwd = Path.cwd()
    output_file = "merged_code.txt"

    print(f"Analyse en cours... (Filtres appliqués depuis {IGNORE_FILENAME})")
    
    files = collect_code_files(input_path)

    count = 0
    with open(output_file, "w", encoding="utf-8") as out:
        for file in files:
            # Ne pas s'inclure soi-même dans le fichier final
            if file.name == output_file:
                continue
                
            try:
                relative_path = file.relative_to(pwd)
            except ValueError:
                relative_path = file.name

            try:
                with open(file, "r", encoding="utf-8") as f:
                    code = f.read()
                
                out.write(f"FILE: {relative_path}\n")
                out.write(code)
                out.write(SEPARATOR)
                count += 1
            except Exception as e:
                print(f"Erreur lecture {relative_path}: {e}")

    print(f"Succès ! {count} fichiers ont été fusionnés dans : {output_file}")

if __name__ == "__main__":
    main()

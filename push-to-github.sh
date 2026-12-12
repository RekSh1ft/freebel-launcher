#!/usr/bin/env bash
# FREEBEL Launcher — Push changes to GitHub (main) without modifying README.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v git >/dev/null 2>&1; then
  echo "Error: git is not installed. Install it first (e.g., sudo apt install git)." >&2
  exit 1
fi

# Locate repository root (works whether repo root is parent folder or freebel-linux itself)
if REPO_ROOT="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null)"; then
  cd "$REPO_ROOT"
else
  if [[ -f "$SCRIPT_DIR/../package.json" || -f "$SCRIPT_DIR/../README.md" ]]; then
    REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
  else
    REPO_ROOT="$SCRIPT_DIR"
  fi
  cd "$REPO_ROOT"
  echo "Initializing git repository in $REPO_ROOT (branch: main)..."
  git init -b main
fi

# Abort any unfinished rebase/merge left over from an earlier interrupted sync
if [[ -d ".git/rebase-merge" || -d ".git/rebase-apply" ]]; then
  echo "Cleaning up interrupted git rebase state..."
  git rebase --abort >/dev/null 2>&1 || rm -rf .git/rebase-merge .git/rebase-apply
fi
if [[ -f ".git/MERGE_HEAD" ]]; then
  echo "Cleaning up interrupted git merge state..."
  git merge --abort >/dev/null 2>&1 || rm -f .git/MERGE_HEAD
fi

# Guard against unresolved git conflict markers in source files
CONFLICT_MATCHES="$(grep -rnE '^(<<<<<<< |=======$|>>>>>>> )' \
  --exclude-dir=.git --exclude-dir=node_modules --exclude-dir=dist --exclude-dir=ui --exclude-dir=__pycache__ \
  --include='*.py' --include='*.ts' --include='*.tsx' --include='*.sh' --include='*.json' \
  . 2>/dev/null | head -n 5 || true)"
if [[ -n "$CONFLICT_MATCHES" ]]; then
  echo "Error: Unresolved git conflict markers detected in source files:" >&2
  echo "$CONFLICT_MATCHES" >&2
  echo "Resolve these conflict markers first before pushing." >&2
  exit 1
fi

# Ensure a GitHub remote ("origin") is configured
if ! git remote get-url origin >/dev/null 2>&1; then
  DEFAULT_REMOTE=""
  for cfg in "$REPO_ROOT/freebel-linux/freebel/config.py" "$REPO_ROOT/freebel/config.py"; do
    if [[ -f "$cfg" ]]; then
      FOUND_URL="$(sed -nE 's/^LAUNCHER_UPDATE_URL[[:space:]]*=[[:space:]]*["'\'']([^"'\'']+)["'\''].*/\1/p' "$cfg" | head -n1)"
      if [[ -n "$FOUND_URL" && "$FOUND_URL" != *"your-username"* ]]; then
        DEFAULT_REMOTE="$FOUND_URL"
      fi
      break
    fi
  done

  if [[ -n "$DEFAULT_REMOTE" ]]; then
    read -r -p "Enter GitHub repo URL [$DEFAULT_REMOTE]: " REMOTE_URL
    REMOTE_URL="${REMOTE_URL:-$DEFAULT_REMOTE}"
  else
    read -r -p "Enter GitHub repo URL (e.g. https://github.com/user/repo.git): " REMOTE_URL
  fi

  if [[ -z "${REMOTE_URL// }" ]]; then
    echo "No GitHub URL provided. Cancelled." >&2
    exit 1
  fi
  git remote add origin "$REMOTE_URL"
fi

# Ensure git user.name and user.email are configured
if ! git config user.name >/dev/null 2>&1 || [[ -z "$(git config user.name)" ]]; then
  read -r -p "Git author name (e.g. Your Name): " GIT_NAME
  [[ -n "${GIT_NAME// }" ]] || { echo "Git user.name is required." >&2; exit 1; }
  git config user.name "$GIT_NAME"
fi

if ! git config user.email >/dev/null 2>&1 || [[ -z "$(git config user.email)" ]]; then
  read -r -p "Git author email: " GIT_EMAIL
  [[ -n "${GIT_EMAIL// }" ]] || { echo "Git user.email is required." >&2; exit 1; }
  git config user.email "$GIT_EMAIL"
fi

# Switch/rename current branch to main
CURRENT_BRANCH="$(git symbolic-ref --short HEAD 2>/dev/null || true)"
if [[ "$CURRENT_BRANCH" != "main" ]]; then
  if git show-ref --verify --quiet refs/heads/main; then
    git checkout main
  elif git rev-parse --verify HEAD >/dev/null 2>&1; then
    git checkout -b main
  else
    git symbolic-ref HEAD refs/heads/main
  fi
fi

# Fetch remote main (if it exists) without touching local working files
REMOTE_HAS_MAIN=0
if git ls-remote --exit-code --heads origin main >/dev/null 2>&1; then
  REMOTE_HAS_MAIN=1
  echo "Fetching origin/main metadata..."
  git fetch origin main
  if ! git rev-parse --verify HEAD >/dev/null 2>&1; then
    git reset --mixed FETCH_HEAD
  fi
fi

# Detect current launcher version for a helpful default commit message
APP_VER=""
for cfg in "$REPO_ROOT/freebel-linux/freebel/config.py" "$REPO_ROOT/freebel/config.py"; do
  if [[ -f "$cfg" ]]; then
    APP_VER="$(sed -nE 's/^VERSION[[:space:]]*=[[:space:]]*["'\'']([^"'\'']+)["'\''].*/\1/p' "$cfg" | head -n1)"
    break
  fi
done
DEFAULT_MSG="${APP_VER:+Update FREEBEL Launcher v$APP_VER}"
DEFAULT_MSG="${DEFAULT_MSG:-Update FREEBEL Launcher}"

COMMIT_MSG="${1:-}"
if [[ -z "${COMMIT_MSG// }" ]]; then
  read -r -p "Commit message [$DEFAULT_MSG]: " COMMIT_MSG
  COMMIT_MSG="${COMMIT_MSG:-$DEFAULT_MSG}"
fi

# Unstage any local README edits or large build artifacts
unstage_excluded() {
  local staged_files f lower_base
  staged_files="$(git diff --cached --name-only 2>/dev/null || true)"
  if [[ -n "$staged_files" ]]; then
    while IFS= read -r f; do
      [[ -z "$f" ]] && continue
      lower_base="$(basename "$f" | tr '[:upper:]' '[:lower:]')"
      if [[ "$lower_base" == readme || "$lower_base" == readme.* \
         || "$f" == dist/* || "$f" == */dist/* \
         || "$f" == *.AppImage || "$f" == *AppDir/* ]]; then
        if git rev-parse --verify HEAD >/dev/null 2>&1; then
          git reset -q HEAD -- "$f" || true
        else
          git rm --cached -q -- "$f" || true
        fi
      fi
    done <<< "$staged_files"
  fi
}

# Untrack dist/ or *.AppImage if previously tracked manually (keeps files on disk)
if git ls-files --error-unmatch dist >/dev/null 2>&1 || [[ -n "$(git ls-files 'dist/*' '*/dist/*' '*.AppImage' '*AppDir/*')" ]]; then
  echo "Untracking dist/ and AppImage build artifacts (keeping files on disk)..."
  git rm -r --cached -q --ignore-unmatch dist '*/dist' '*.AppImage' '*AppDir' || true
fi

# Stage all project changes except README files, build outputs, and Python caches
unstage_excluded
git add -A -- . \
  ':(exclude)README' \
  ':(exclude)README.*' \
  ':(exclude)readme' \
  ':(exclude)readme.*' \
  ':(exclude)*/README' \
  ':(exclude)*/README.*' \
  ':(exclude)*/readme' \
  ':(exclude)*/readme.*' \
  ':(exclude)dist' \
  ':(exclude)dist/*' \
  ':(exclude)*/dist' \
  ':(exclude)*/dist/*' \
  ':(exclude)*.AppImage' \
  ':(exclude)*AppDir' \
  ':(exclude)*AppDir/*' \
  ':(exclude)__pycache__' \
  ':(exclude)*/__pycache__' \
  ':(exclude)*.pyc' || git add -A
unstage_excluded

# Preserve origin/main's exact README blobs in the index (never overwriting or deleting GitHub's README)
if [[ "$REMOTE_HAS_MAIN" -eq 1 ]]; then
  while IFS=$'\t' read -r meta path; do
    [[ -z "$path" ]] && continue
    lower_base="$(basename "$path" | tr '[:upper:]' '[:lower:]')"
    if [[ "$lower_base" == readme || "$lower_base" == readme.* ]]; then
      mode="${meta%% *}"
      rest="${meta#* }"
      sha="${rest##* }"
      if [[ -n "$mode" && -n "$sha" ]]; then
        git update-index --add --cacheinfo "$mode","$sha","$path"
      fi
    fi
  done < <(git ls-tree -r origin/main)
fi

if git diff --cached --quiet; then
  echo "No non-README changes to commit."
else
  echo "Files staged for commit (README and AppImage outputs untouched):"
  git diff --cached --name-status
  git commit -m "$COMMIT_MSG"
fi

# Strip any blobs >= 95 MB from local commit history so GitHub accepts the push
if git rev-parse --verify HEAD >/dev/null 2>&1; then
  LARGE_OBJECTS="$(git rev-list --objects HEAD | git cat-file --batch-check='%(objecttype) %(objectname) %(objectsize) %(rest)' | awk '$1 == "blob" && $3 >= 99614720 { print $4 " (" int($3/1048576) " MB)" }' || true)"
  if [[ -n "$LARGE_OBJECTS" ]]; then
    echo "Found files over GitHub's 100 MB limit in local commit history:"
    echo "$LARGE_OBJECTS"
    echo "Cleaning dist/ and AppImage build artifacts from local git history..."
    FILTER_BRANCH_SQUELCH_WARNING=1 git filter-branch --force --index-filter \
      'git ls-files -z dist "*/dist/*" "*.AppImage" "*AppDir/*" FREEBEL_Launcher.AppDir "*/FREEBEL_Launcher.AppDir/*" | xargs -0 -r git rm -rf --cached --ignore-unmatch --' \
      --prune-empty HEAD
    rm -rf .git/refs/original/
    git reflog expire --expire=now --all
    git gc --prune=now --aggressive
  fi
fi

# Push cleanly to main without pulling/reverting local UI or code from an outdated remote
echo "Pushing to origin main..."
if [[ "$REMOTE_HAS_MAIN" -eq 1 ]]; then
  if git merge-base --is-ancestor origin/main HEAD 2>/dev/null; then
    git push -u origin main
  else
    REMOTE_OID="$(git rev-parse origin/main)"
    echo "Updating diverged origin/main cleanly while keeping GitHub's README unchanged..."
    git push --force-with-lease="refs/heads/main:$REMOTE_OID" -u origin main
  fi
else
  git push -u origin main
fi
echo "Done! Pushed to GitHub (main) with README kept unchanged."

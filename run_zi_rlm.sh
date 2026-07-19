#!/usr/bin/env bash
# =============================================================================
#  ZI_RLM — скрипт автозапуска (полный bootstrap)
# =============================================================================
#  Что делает:
#    1. Определяет папку с программой (главный вопрос — путь).
#    2. Создаёт/обновляет .venv и ставит зависимости (идемпотентно).
#    3. Проверяет окружение: docker / bwrap / tesseract / libreoffice.
#    4. Спрашивает host/port, API-ключ, storage-папку, эндпоинты LLM
#       (все, кроме пути, — необязательные: Enter = значение по умолчанию).
#    5. Запускает сайдкар (uvicorn) на выбранных host:port.
#
#  Запуск повторно безопасен. Ответы сохраняются и переиспользуются.
#
#  Флаги:
#    --reconfigure   заново задать все вопросы (игнорировать сохранённые ответы)
#    --reinstall     пересоздать .venv и переустановить зависимости
#    --check         только проверка окружения, без запуска сервера
#    --yes           не задавать вопросы (взять сохранённые/дефолтные значения)
#    -h | --help     помощь
#
#  ПРИОРИТЕТ КОНФИГА: значения, заданные здесь, экспортируются как переменные
#  окружения ZI_RLM_* и имеют приоритет над config.json / админкой (env > json).
#  Оставьте поле пустым — этим параметром будет управлять админка (config.json).
# =============================================================================

set -Eeuo pipefail

# ─────────────────────────────────────────────────────────────────────────────
#  ↓↓↓  ЕДИНСТВЕННОЕ, ЧТО ОБЫЧНО НУЖНО ПОМЕНЯТЬ — ПУТЬ К ПАПКЕ С ПРОГРАММОЙ  ↓↓↓
#  Можно оставить пустым ("") — тогда скрипт спросит путь интерактивно
#  (по умолчанию подставит папку, где лежит сам скрипт).
PROGRAM_DIR=""
# ─────────────────────────────────────────────────────────────────────────────

# --- цвета/логи -------------------------------------------------------------
if [[ -t 1 ]]; then
  C_RED=$'\033[31m'; C_GRN=$'\033[32m'; C_YEL=$'\033[33m'; C_CYN=$'\033[36m'; C_BLD=$'\033[1m'; C_RST=$'\033[0m'
else
  C_RED=''; C_GRN=''; C_YEL=''; C_CYN=''; C_BLD=''; C_RST=''
fi
info()  { printf '%s[i]%s %s\n'  "$C_CYN" "$C_RST" "$*"; }
ok()    { printf '%s[+]%s %s\n'  "$C_GRN" "$C_RST" "$*"; }
warn()  { printf '%s[!]%s %s\n'  "$C_YEL" "$C_RST" "$*" >&2; }
err()   { printf '%s[x]%s %s\n'  "$C_RED" "$C_RST" "$*" >&2; }
die()   { err "$*"; exit 1; }
trap 'err "Прервано на строке $LINENO (команда: $BASH_COMMAND)"' ERR

# --- разбор флагов ----------------------------------------------------------
DO_RECONFIGURE=0; DO_REINSTALL=0; CHECK_ONLY=0; ASSUME_YES=0
for arg in "$@"; do
  case "$arg" in
    --reconfigure) DO_RECONFIGURE=1 ;;
    --reinstall)   DO_REINSTALL=1 ;;
    --check)       CHECK_ONLY=1 ;;
    --yes|-y)      ASSUME_YES=1 ;;
    -h|--help)
      sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) die "Неизвестный флаг: $arg (см. --help)" ;;
  esac
done

# --- путь к самому скрипту ---------------------------------------------------
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd -P)"

# --- ввод с дефолтом ---------------------------------------------------------
# ask VARNAME "Текст вопроса" "значение-по-умолчанию" [secret]
ask() {
  local __var="$1" __prompt="$2" __default="${3:-}" __secret="${4:-}" __reply=""
  if [[ "$ASSUME_YES" == "1" ]]; then
    printf -v "$__var" '%s' "$__default"; return 0
  fi
  local __hint=""
  if [[ -n "$__default" ]]; then __hint=" [${__default}]"; fi
  if [[ "$__secret" == "secret" ]]; then
    printf '%s%s%s%s: ' "$C_BLD" "$__prompt" "$C_RST" "$__hint" >&2
    read -r -s __reply || __reply=""; printf '\n' >&2
  else
    printf '%s%s%s%s: ' "$C_BLD" "$__prompt" "$C_RST" "$__hint" >&2
    read -r __reply || __reply=""
  fi
  if [[ -z "$__reply" ]]; then __reply="$__default"; fi
  printf -v "$__var" '%s' "$__reply"
}

confirm() { # confirm "вопрос" -> 0/1 (по умолчанию yes)
  if [[ "$ASSUME_YES" == "1" ]]; then return 0; fi
  local __r=""; printf '%s%s%s [Y/n]: ' "$C_BLD" "$1" "$C_RST" >&2; read -r __r || __r=""
  case "${__r,,}" in n|no|нет) return 1 ;; *) return 0 ;; esac
}

# ============================================================================
#  ШАГ 1. Папка с программой
# ============================================================================
if [[ -z "$PROGRAM_DIR" ]]; then
  default_dir="$SCRIPT_DIR"
  [[ -f "$SCRIPT_DIR/openwebui_zi_rlm/__main__.py" ]] || default_dir="$PWD"
  ask PROGRAM_DIR "Путь к папке с программой ZI_RLM" "$default_dir"
fi
PROGRAM_DIR="$(cd -- "${PROGRAM_DIR/#\~/$HOME}" >/dev/null 2>&1 && pwd -P)" \
  || die "Папка не найдена: $PROGRAM_DIR"
[[ -f "$PROGRAM_DIR/openwebui_zi_rlm/__main__.py" ]] \
  || die "В '$PROGRAM_DIR' нет openwebui_zi_rlm/ — это не папка ZI_RLM."
[[ -f "$PROGRAM_DIR/openwebui_zi_rlm_requirements.txt" ]] \
  || die "Нет openwebui_zi_rlm_requirements.txt в '$PROGRAM_DIR'."
ok "Папка программы: $PROGRAM_DIR"

CONF_FILE="${ZI_RLM_LAUNCH_CONF:-$PROGRAM_DIR/.zi_rlm_launch.conf}"
VENV_DIR="$PROGRAM_DIR/.venv"
REQ_FILE="$PROGRAM_DIR/openwebui_zi_rlm_requirements.txt"

# ============================================================================
#  ШАГ 2. Python + .venv + зависимости (идемпотентно)
# ============================================================================
PYTHON_BIN="$(command -v python3 || true)"
[[ -n "$PYTHON_BIN" ]] || die "python3 не найден. Установите Python 3.10+."
PY_OK="$("$PYTHON_BIN" -c 'import sys; print(1 if sys.version_info[:2]>=(3,10) else 0)')"
[[ "$PY_OK" == "1" ]] || die "Нужен Python 3.10+. Сейчас: $("$PYTHON_BIN" --version 2>&1)"
ok "Python: $("$PYTHON_BIN" --version 2>&1)"

if [[ "$DO_REINSTALL" == "1" && -d "$VENV_DIR" ]]; then
  warn "Удаляю существующий .venv (--reinstall)…"; rm -rf "$VENV_DIR"
fi
if [[ ! -d "$VENV_DIR" ]]; then
  info "Создаю виртуальное окружение: $VENV_DIR"
  "$PYTHON_BIN" -m venv "$VENV_DIR" || die "Не удалось создать venv."
fi
VENV_PY="$VENV_DIR/bin/python"
[[ -x "$VENV_PY" ]] || die "В venv нет python: $VENV_PY"

# Устанавливаем зависимости только если requirements изменились (или --reinstall).
REQ_HASH="$(sha256sum "$REQ_FILE" | awk '{print $1}')"
REQ_MARKER="$VENV_DIR/.zi_rlm_requirements.sha256"
need_install=1
if [[ -f "$REQ_MARKER" && "$(cat "$REQ_MARKER" 2>/dev/null)" == "$REQ_HASH" ]]; then need_install=0; fi
if [[ "$need_install" == "1" ]]; then
  warn "Установка полного набора зависимостей. Для лёгкого сервера используйте requirements-core.txt."
  if confirm "Продолжить установку зависимостей?"; then
    "$VENV_PY" -m pip install --upgrade pip >/dev/null 2>&1 || warn "pip upgrade не удался — продолжаю."
    "$VENV_PY" -m pip install -r "$REQ_FILE" || die "pip install завершился ошибкой."
    printf '%s\n' "$REQ_HASH" > "$REQ_MARKER"
    ok "Зависимости установлены."
  else
    warn "Установка пропущена — сервер может не запуститься без зависимостей."
  fi
else
  ok "Зависимости актуальны (requirements не менялись)."
fi

# Контрольная проверка ключевых импортов.
if ! "$VENV_PY" -c 'import uvicorn, fastapi, faiss, numpy' >/dev/null 2>&1; then
  warn "Не все ключевые пакеты импортируются (uvicorn/fastapi/faiss/numpy)."
  warn "Перезапустите с --reinstall, если сервер не стартует."
fi

# ============================================================================
#  ШАГ 3. Проверка системных зависимостей (предупреждения, не блокируют)
# ============================================================================
info "Проверка окружения для песочницы RLM (/srlm) и извлечения текста:"
docker_ok=0
if command -v docker >/dev/null 2>&1; then
  if docker ps >/dev/null 2>&1; then docker_ok=1; ok "docker: установлен и доступен"
  else warn "docker установлен, но НЕ доступен (демон выключен или пользователь не в группе 'docker')."
  fi
else
  info "docker: не установлен"
fi
bwrap_ok=0
command -v bwrap >/dev/null 2>&1 && { bwrap_ok=1; ok "bwrap: установлен"; } || info "bwrap: не установлен"

if [[ "$docker_ok" == "0" && "$bwrap_ok" == "1" ]]; then
  info "Песочница RLM (/srlm) будет использовать bwrap (Docker недоступен)."
  info "  Работает и из .venv: интерпретатор резолвится к системному python3 и"
  info "  бинд-монтируется в песочницу (исправлено)."
  info "  Для более сильной изоляции можно включить Docker:"
  info "    sudo usermod -aG docker \"$USER\" && newgrp docker  (auto выберет Docker)."
fi
if [[ "$docker_ok" == "0" && "$bwrap_ok" == "0" ]]; then
  warn "Нет ни docker, ни bwrap — Recursive Language Model (/srlm) вернёт 503."
  warn "Остальной функционал сайдкара будет работать."
fi
command -v tesseract  >/dev/null 2>&1 && ok "tesseract: установлен (OCR-CPU)" || info "tesseract: нет (OCR через tesseract недоступен)"
if command -v soffice >/dev/null 2>&1 || command -v libreoffice >/dev/null 2>&1; then
  ok "libreoffice/soffice: установлен (.doc/.rtf/.odt)"
else
  warn "libreoffice не найден — извлечение из .doc/.rtf/.odt не будет работать."
fi

# ============================================================================
#  ШАГ 4. Параметры запуска (host/port, API-ключ, storage, LLM)
# ============================================================================
# Значения по умолчанию.
HOST="127.0.0.1"; PORT="8766"
API_KEY=""; STORAGE_DIR=""
OLLAMA_BASE_URL=""
EMBEDDING_PROVIDER=""; EMBEDDING_MODEL=""; EMBEDDING_BASE_URL=""; EMBEDDING_API_KEY=""
GEN_PROVIDER=""; GEN_BASE_URL=""; GEN_MODEL=""; GEN_API_KEY=""

# Загружаем сохранённые ответы, если есть и не --reconfigure.
if [[ -f "$CONF_FILE" && "$DO_RECONFIGURE" != "1" ]]; then
  # shellcheck disable=SC1090
  source "$CONF_FILE"
  ok "Загружены сохранённые параметры: $CONF_FILE (для изменения: --reconfigure)"
fi

if [[ "$DO_RECONFIGURE" == "1" || ( ! -f "$CONF_FILE" && "$ASSUME_YES" != "1" ) ]]; then
  echo
  info "Параметры запуска. Enter = значение по умолчанию/в скобках. Пусто = управляет админка."
  ask HOST "Host для прослушивания (0.0.0.0 = доступ извне/Docker)" "$HOST"
  ask PORT "Port" "$PORT"

  # API-ключ
  if [[ -z "$API_KEY" ]] && command -v openssl >/dev/null 2>&1; then
    if confirm "Сгенерировать случайный API-ключ?"; then
      API_KEY="$(openssl rand -hex 32)"; ok "API-ключ сгенерирован."
    fi
  fi
  if [[ -z "$API_KEY" ]]; then ask API_KEY "API-ключ (X-API-Key; пусто = без ключа)" "$API_KEY" secret; fi

  ask STORAGE_DIR "Storage-папка (индексы/SQLite/загрузки; пусто = <папка>/openwebui_zi_rlm_storage)" "$STORAGE_DIR"

  echo
  info "Эндпоинты LLM (пусто = брать из админки/config.json):"
  ask OLLAMA_BASE_URL "Ollama base URL" "${OLLAMA_BASE_URL:-http://127.0.0.1:11434}"
  ask EMBEDDING_PROVIDER "Провайдер эмбеддингов (ollama|openai)" "${EMBEDDING_PROVIDER:-ollama}"
  ask EMBEDDING_MODEL "Модель эмбеддингов (напр. bge-m3)" "$EMBEDDING_MODEL"
  if [[ "${EMBEDDING_PROVIDER,,}" == "openai" ]]; then
    ask EMBEDDING_BASE_URL "Embedding base URL (/v1)" "$EMBEDDING_BASE_URL"
    ask EMBEDDING_API_KEY "Embedding API key" "$EMBEDDING_API_KEY" secret
  fi
  ask GEN_PROVIDER "Провайдер генерации для Deep/RLM/Compliance (ollama|openai)" "${GEN_PROVIDER:-ollama}"
  ask GEN_MODEL "Модель генерации (напр. qwen2.5 / local-llama)" "$GEN_MODEL"
  if [[ "${GEN_PROVIDER,,}" == "openai" ]]; then
    ask GEN_BASE_URL "Generation base URL (/v1, напр. http://127.0.0.1:8081/v1)" "$GEN_BASE_URL"
    ask GEN_API_KEY "Generation API key (НЕ ключ сайдкара)" "$GEN_API_KEY" secret
  fi

  # Сохраняем ответы (640) для повторных запусков.
  umask 077
  {
    echo "# ZI_RLM launch config — автогенерация $(date '+%Y-%m-%d %H:%M:%S')"
    for v in HOST PORT API_KEY STORAGE_DIR OLLAMA_BASE_URL \
             EMBEDDING_PROVIDER EMBEDDING_MODEL EMBEDDING_BASE_URL EMBEDDING_API_KEY \
             GEN_PROVIDER GEN_BASE_URL GEN_MODEL GEN_API_KEY; do
      printf '%s=%q\n' "$v" "${!v}"
    done
  } > "$CONF_FILE"
  ok "Параметры сохранены: $CONF_FILE"
fi

# Предупреждение про небезопасную конфигурацию.
if [[ "$HOST" != "127.0.0.1" && "$HOST" != "localhost" && -z "$API_KEY" ]]; then
  warn "Host=$HOST (доступен извне), но API-ключ пуст — сайдкар будет открыт без аутентификации."
  warn "Рекомендуется задать API-ключ (перезапустите с --reconfigure)."
fi

# ============================================================================
#  ШАГ 5. Экспорт env (только непустые) и запуск
# ============================================================================
export_if_set() { local name="$1" val="$2"; if [[ -n "$val" ]]; then export "$name=$val"; fi; }
export_if_set ZI_RLM_API_KEY                 "$API_KEY"
export_if_set ZI_RLM_STORAGE_DIR             "$STORAGE_DIR"
export_if_set ZI_RLM_OLLAMA_BASE_URL         "$OLLAMA_BASE_URL"
export_if_set ZI_RLM_EMBEDDING_PROVIDER      "$EMBEDDING_PROVIDER"
export_if_set ZI_RLM_EMBEDDING_MODEL         "$EMBEDDING_MODEL"
export_if_set ZI_RLM_EMBEDDING_BASE_URL      "$EMBEDDING_BASE_URL"
export_if_set ZI_RLM_EMBEDDING_API_KEY       "$EMBEDDING_API_KEY"
export_if_set ZI_RLM_DEEP_GENERATION_PROVIDER "$GEN_PROVIDER"
export_if_set ZI_RLM_DEEP_GENERATION_BASE_URL "$GEN_BASE_URL"
export_if_set ZI_RLM_DEEP_GENERATION_MODEL    "$GEN_MODEL"
export_if_set ZI_RLM_DEEP_GENERATION_API_KEY  "$GEN_API_KEY"

if [[ "$CHECK_ONLY" == "1" ]]; then
  ok "Проверка окружения завершена (--check). Сервер НЕ запускается."
  exit 0
fi

echo
ok "Запуск ZI_RLM на http://${HOST}:${PORT}"
info "Админка:  http://${HOST}:${PORT}/ui"
info "Health:   http://${HOST}:${PORT}/health"
info "OpenAPI:  http://${HOST}:${PORT}/docs"
info "Остановка: Ctrl+C"
echo

# Запускаем uvicorn напрямую: точка входа python -m openwebui_zi_rlm жёстко
# зашивает 127.0.0.1:8766 и игнорирует host/port, поэтому используем uvicorn.
cd "$PROGRAM_DIR"
exec "$VENV_PY" -m uvicorn openwebui_zi_rlm.server:app --host "$HOST" --port "$PORT"

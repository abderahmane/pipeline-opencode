
#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="${1:-.env}"

if [[ ! -f "$ENV_FILE" ]]; then
    if [[ -f .env.example ]]; then
        cp .env.example "$ENV_FILE"
    else
        touch "$ENV_FILE"
    fi
fi

set_env() {
    local key="$1"
    local value="$2"

    if grep -qE "^[[:space:]]*${key}=" "$ENV_FILE"; then
        sed -i.bak -E \
            "s|^[[:space:]]*${key}=.*|${key}=${value}|" "$ENV_FILE"
    else
        printf '%s=%s\n' "$key" "$value" >> "$ENV_FILE"
    fi
}

echo "Activation des contrôles ECC..."

# ECC : moteur principal
set_env ECC_ENABLED true
set_env ECC_HOOK_PROFILE strict
set_env ECC_USE_PLAN_SKILL true
set_env ECC_USE_TDD_WORKFLOW true

# Revues de code et sécurité
set_env ECC_CODE_REVIEW_ENABLED true
set_env ECC_SECURITY_REVIEW_ENABLED true
set_env ECC_SECURITY_REVIEW_BLOCKING true
set_env ECC_REVIEWS_FAIL_CLOSED true
set_env ECC_INVOKE_COMMANDS true

# Correction après revue bloquante
set_env ECC_REVIEW_FIX_MAX_ATTEMPTS 1

# Commande ECC /plan pour la revue de conception
set_env DESIGN_REVIEW_USE_ECC_PLAN true

echo "Activation des contrôles EGM / Goldfish..."

# Revue de conception EGM
set_env DESIGN_REVIEW_ENABLED true
set_env DESIGN_REVIEW_REQUIRED true
set_env DESIGN_REVIEW_MAX_CYCLES 1
set_env DESIGN_REVIEW_REVIEWERS design,requirements,security

echo "Activation des contrôles de sécurité complémentaires..."

# Analyse statique et dépendances
set_env SEMGREP_ENABLED true
set_env TRIVY_ENABLED true
set_env SECURITY_SCAN_BLOCKING true
set_env SECURITY_SCAN_SCOPE changed

# AgentShield
set_env ECC_AGENTSHIELD_ENABLED true
set_env ECC_AGENTSHIELD_BLOCKING true

# Recherche de secrets
set_env SECRET_SCAN_ENABLED true
set_env SECRET_SCAN_BLOCKING true

# Intégrité avant publication
set_env PUBLISH_INTEGRITY_CHECK true

echo ""
echo "=========================================="
echo " ECC + EGM : CONFIGURATION ACTIVÉE"
echo "=========================================="
echo "Fichier : $ENV_FILE"
echo ""
echo "Vérification recommandée :"
echo "docker compose run --rm pipeline python3 main.py --check-config"
echo ""
echo "Puis :"
echo "make lint && make test"


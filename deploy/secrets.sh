# Secret Manager helpers for the deploy scripts (source it; needs PROJECT and retry()).
#
# Other teams keep their secrets in the same project, so these helpers only ever touch a secret that carries the
# label app=<owner>, which they set when they make one. A secret of the same name made by anyone else is never read,
# changed or shared, and the deploy stops instead. Nothing here deletes a secret or a version.
#
#   check_secrets OWNER NAME...      stop (return 1) unless every NAME is missing or labelled app=OWNER
#   put_secret OWNER NAME VALUE SA   make NAME (labelled app=OWNER) with VALUE, or a random value when VALUE is empty;
#                                    if it is already OWNER's, add VALUE as its new version when it differs. Then let SA read it.
#   secret_is_mine OWNER NAME        true if NAME exists and is labelled app=OWNER

# _secret_label NAME: prints its app label. Returns 0 if it exists, 2 if not, 1 if it can't be read.
_secret_label(){
  local err out; err="$(mktemp)"
  if out="$(gcloud secrets describe "$1" --project "$PROJECT" --format='value(labels.app)' 2>"$err")"; then
    rm -f "$err"; printf '%s' "$out"; return 0
  fi
  if grep -q "NOT_FOUND" "$err"; then rm -f "$err"; return 2; fi
  head -3 "$err" | sed 's/^/     /' >&2; rm -f "$err"; return 1
}

check_secrets(){
  local owner="$1" s lab rc; shift
  for s in "$@"; do
    lab="$(_secret_label "$s")"; rc=$?
    case $rc in
      0) [ "$lab" = "$owner" ] || { echo "   The secret $s already exists but isn't labelled app=${owner}, so it may be another team's. It was not touched."; return 1; };;
      2) ;;
      *) echo "   Can't check the secret $s, so nothing was touched."; return 1;;
    esac
  done
}

secret_is_mine(){ local lab; lab="$(_secret_label "$2" 2>/dev/null)" && [ "$lab" = "$1" ]; }

put_secret(){
  local owner="$1" name="$2" value="$3" sa="$4" lab rc
  lab="$(_secret_label "$name")"; rc=$?
  if [ $rc = 2 ]; then
    { if [ -n "$value" ]; then printf '%s' "$value"; else python -c "import secrets; print(secrets.token_hex(32), end='')"; fi; } \
      | gcloud secrets create "$name" --data-file=- --project "$PROJECT" --labels "app=${owner}" --quiet >/dev/null \
      || { echo "   Can't create the secret $name (needs Secret Manager Admin)."; return 1; }
  elif [ $rc = 0 ] && [ "$lab" = "$owner" ]; then
    if [ -n "$value" ] && [ "$value" != "$(gcloud secrets versions access latest --secret "$name" --project "$PROJECT" 2>/dev/null)" ]; then
      printf '%s' "$value" | gcloud secrets versions add "$name" --data-file=- --project "$PROJECT" --quiet >/dev/null \
        || { echo "   Can't update the secret $name."; return 1; }
    fi
  else
    echo "   The secret $name isn't labelled app=${owner}, so it was not touched."; return 1
  fi
  retry 3 "secret $name -> $sa" gcloud secrets add-iam-policy-binding "$name" --project "$PROJECT" \
    --member "serviceAccount:${sa}" --role roles/secretmanager.secretAccessor --quiet >/dev/null
}

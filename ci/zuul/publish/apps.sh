#!/usr/bin/env bash
# Zuul's app publishing, the job aid-publish-apps in post (ci/zuul/publish.md): on a merge into main, every application
# whose payload the merge changed is built, checked and published unless its version already exists. Missing index
# entries for existing current versions are repaired on every push, including unrelated ones.
#
#   ci/zuul/publish/apps.sh build    which apps publish; each one's image promoted from the gate's candidate of this
#                                    tree, or else built and checked; its declaration written
#   ci/zuul/publish/apps.sh push     each built image through the pusher (Zuul's token: CI_PUBLISH_TOKEN_FILE), then
#                                    to the public registry while it publishes (CI_PUBLIC_REGISTRY_TOKEN_FILE); an
#                                    app that fails here fails the job in record, once the others are indexed
#   ci/zuul/publish/apps.sh record   each pushed image's declaration into the index (the App's: CI_GITHUB_TOKEN_FILE)
#   ci/zuul/publish/apps.sh report   after a failure: open or comment on the push's issue, and ask the operator there
#                                    to run post again for it (#2594)
#
# Each step of push and record that reaches the pusher, a registry or the index branch runs through job-env.sh's retry;
# each is idempotent, and a rerun for the same push publishes and records only what is missing (ci/zuul/publish.md,
# "Retries and the operator's page"). Each copy through the pusher or to the public registry is bounded by
# ci/zuul/publish/budget.mjs (15 minutes default, matching aid-zuul-config's publish_endpoints, retries included) and by
# the job's remaining time inside the tenant's max-job-timeout (deploy/zuul/server/config/main.yaml): build bounds each
# app build and stops before eating push + record reserves, and push completes each app's required copies before moving
# on, stopping before record's reserve so record always indexes completed work and defers the rest to a continuation run
# (#2482).
#
# One playbook each, so that each credential is made just before it is used, and only where: Zuul signs the pusher's
# token as push's playbook starts, for at most three hours, and the App's tokens last an hour. What a stage decided and
# made is kept under $ZUUL_STATE/apps/<app>/ for the next. A new image is the one the gate built and checked from this
# very tree (#2593; ci/zuul/publish.md, "Promotion"), and built and checked here only while ci/image-promotion.json
# allows it when there is none; an existing release keeps its published digest.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
# shellcheck source=ci/zuul/publish/job-env.sh
. ci/zuul/publish/job-env.sh

stage=${1:-}
apps=$ZUUL_STATE/apps

case $stage in
  build)
    rm -rf "$apps"
    mkdir -p "$apps"
    date +%s > "$apps/started-at"
    trap 'node ci/image-run.mjs cleanup || true' EXIT
    node ci/zuul/publish/app-plan.mjs "$apps/plan"
    # The index's head for push's mirror, which has no GitHub credential (#180); nothing while not publishing publicly.
    node ci/public-registry.mjs snapshot "$apps/index.json"
    public_publish=false
    [ -f "$apps/index.json" ] && public_publish=true
    plan_total=$(wc -l < "$apps/plan" | tr -d '[:space:]')
    built=0
    max_build_s=0
    budget_exhausted=0
    budget_reason=""
    deferred=()
    while read -r APP existing; do
      [ -n "$APP" ] || continue
      if [ "$budget_exhausted" -eq 1 ]; then
        deferred+=("$APP")
        continue
      fi
      min_build=0
      if [ "$built" -gt 0 ] && [ "$existing" = build ]; then
        min_build=$max_build_s
      fi
      node ci/zuul/publish/budget.mjs check --job apps --stage build --started-at "$(cat "$apps/started-at")" \
        --planned "$built" --min-build-seconds "$min_build" --public-publish "$public_publish" > "$apps/budget"
      if [ "$(output "$apps/budget" can_start)" != true ]; then
        if [ "$built" -eq 0 ]; then
          echo "apps build: cannot start $APP ($(output "$apps/budget" reason))." >&2
          exit 1
        fi
        budget_exhausted=1
        budget_reason=$(output "$apps/budget" reason)
        deferred+=("$APP")
        continue
      fi
      build_timeout=$(output "$apps/budget" timeout)
      app_started=$(date +%s)
      export APP
      dir=$apps/$APP
      mkdir -p "$dir"
      if [ "$existing" = build ]; then
        promo_status=0
        CI_BUILD_TIMEOUT_SECONDS=$build_timeout promoted "$dir/promoted" "$APP" || promo_status=$?
        if [ "$promo_status" -eq 0 ]; then
          echo "== $APP: promoted the gate's image; declare"
          # What push reads of the app (its version and repository), as app_image writes it.
          outputs "$dir/source" node ci/app-image.mjs "$APP"
          IMAGE=$(output "$dir/promoted" "$APP")
          echo "$IMAGE" > "$dir/image"
          digest=${IMAGE##*@}
        elif [ "$promo_status" -eq 124 ]; then
          rm -rf "$dir"
          if [ "$built" -eq 0 ]; then
            echo "apps build: promotion of $APP exceeded the ${build_timeout}s build budget." >&2
            exit 1
          fi
          budget_exhausted=1
          budget_reason="job timeout $(output "$apps/budget" job_timeout)s (deploy/zuul/server/config/main.yaml): promotion of $APP exceeded the remaining ${build_timeout}s build budget"
          deferred+=("$APP")
          continue
        else
          # Recompute the remaining build budget after promotion failed so promotion + fallback share one budget.
          node ci/zuul/publish/budget.mjs check --job apps --stage build --started-at "$(cat "$apps/started-at")" \
            --planned "$built" --min-build-seconds "$min_build" --public-publish "$public_publish" > "$apps/budget"
          if [ "$(output "$apps/budget" can_start)" != true ]; then
            rm -rf "$dir"
            if [ "$built" -eq 0 ]; then
              echo "apps build: cannot start fallback build of $APP ($(output "$apps/budget" reason))." >&2
              exit 1
            fi
            budget_exhausted=1
            budget_reason=$(output "$apps/budget" reason)
            deferred+=("$APP")
            continue
          fi
          fallback_timeout=$(output "$apps/budget" timeout)
          echo "== $APP: build, check and declare"
          build_status=0
          # shellcheck disable=SC2016 # expanded by the bounded subshell
          APP="$APP" dir="$dir" timeout --kill-after=30 "$fallback_timeout" bash -euo pipefail -c '
            . ci/zuul/steps.sh
            app_image "$APP" "$dir"
          ' || build_status=$?
          if [ "$build_status" -eq 124 ]; then
            rm -rf "$dir"
            node ci/image-run.mjs cleanup || true
            if [ "$built" -eq 0 ]; then
              echo "apps build: build of $APP exceeded the ${fallback_timeout}s build budget." >&2
              exit 1
            fi
            budget_exhausted=1
            budget_reason="job timeout $(output "$apps/budget" job_timeout)s (deploy/zuul/server/config/main.yaml): build of $APP exceeded the remaining ${fallback_timeout}s build budget"
            deferred+=("$APP")
            continue
          elif [ "$build_status" -ne 0 ]; then
            exit "$build_status"
          fi
          IMAGE=$(output "$dir/build" image)
          echo "$IMAGE" > "$dir/image"
          digest=${IMAGE##*@}
        fi
      else
        echo "== $APP: recover existing $existing without rebuilding or pushing"
        digest=$existing
        printf 'digest=%s\n' "$digest" > "$dir/published"
        printf 'Recovering %s@%s in the release index.\n' "$APP" "$digest" >> "$GITHUB_STEP_SUMMARY"
      fi
      # Pin the checked digest for a new image, or the release registry's digest for an existing version.
      node ci/release-app.mjs "$APP" "$digest"
      cp released/declaration.json "$dir/declaration.json"
      echo "$APP" >> "$apps/list"
      built=$((built + 1))
      app_duration=$(( $(date +%s) - app_started ))
      if [ "$existing" = build ] && [ "$app_duration" -gt "$max_build_s" ]; then
        max_build_s=$app_duration
      fi
    done < "$apps/plan"
    if [ ${#deferred[@]} -gt 0 ]; then
      printf '%s\n' "${deferred[@]}" > "$apps/build-deferred"
      printf '%s\n' "$budget_reason" > "$apps/budget-reason"
      echo "apps build: stopped after $built of $plan_total app(s) (${budget_reason}); deferring ${#deferred[@]} app(s) for a continuation run: ${deferred[*]}" >&2
      echo "Deferred ${#deferred[@]} app(s) in build (${budget_reason}): ${deferred[*]}." >> "$GITHUB_STEP_SUMMARY"
    fi
    [ -f "$apps/list" ] && echo "To publish: $(tr '\n' ' ' < "$apps/list")" || echo "No new app version or missing index entry, or ci/publisher names another CI: nothing to publish."
    ;;
  push)
    : "${CI_PUBLISH_TOKEN_FILE:?push needs the pusher token}"
    [ -f "$apps/started-at" ] || date +%s > "$apps/started-at"
    if [ ! -f "$apps/list" ]; then
      # No new version, but the public registry may be switched on (#180): it gets every image the index lists all the
      # same, before record names it. Nothing while not publishing (build wrote no snapshot).
      if [ -f "$apps/index.json" ]; then
        mirror_status=0
        mirror_public apps "$(cat "$apps/started-at")" "$apps/index.json" 0 "$apps" || mirror_status=$?
        if [ "$mirror_status" -eq 124 ]; then
          # Hand off to record so outcome.json is written and migrate is skipped until all images are mirrored.
          exit 0
        elif [ "$mirror_status" -ne 0 ]; then
          exit "$mirror_status"
        fi
      fi
      echo "Nothing to publish."; exit 0
    fi
    public_publish=0
    index_has_registry=0
    if [ -f "$apps/index.json" ]; then
      public_publish=1
      if jq -e '.registry != null' "$apps/index.json" >/dev/null 2>&1; then
        index_has_registry=1
      fi
    fi
    push_total=0
    while read -r APP; do
      [ -n "$APP" ] || continue
      dir=$apps/$APP
      if [ -f "$dir/image" ] || { [ "$public_publish" -eq 1 ] && [ -f "$dir/published" ]; }; then
        push_total=$((push_total + 1))
      fi
    done < "$apps/list"
    pushed_ok=0
    ready_for_record=0
    failed=()
    deferred=()
    budget_exhausted=0
    budget_reason=""
    rm -f "$apps/push-failed" "$apps/push-deferred" "$apps/mirror-copied" "$apps/mirror-deferred"
    # When turning the public registry on for the first time alongside new app versions, mirror existing index images
    # first so record never writes `.registry` before every listed image exists in the public registry.
    if [ "$public_publish" -eq 1 ] && [ "$index_has_registry" -eq 0 ]; then
      mirror_status=0
      mirror_public apps "$(cat "$apps/started-at")" "$apps/index.json" 0 "$apps" || mirror_status=$?
      if [ "$mirror_status" -eq 124 ]; then
        budget_exhausted=1
        budget_reason=$(cat "$apps/budget-reason")
        while read -r APP; do
          [ -n "$APP" ] || continue
          rm -f "$apps/$APP/published"
          deferred+=("$APP")
        done < "$apps/list"
      elif [ "$mirror_status" -ne 0 ]; then
        exit "$mirror_status"
      fi
    fi
    # Complete each app's required copies (release registry via pusher, then public registry if enabled) before spending
    # budget on further apps: exhausting the budget on a later app never discards earlier completed apps (#2482).
    if [ "$budget_exhausted" -eq 0 ]; then
      while read -r APP; do
        [ -n "$APP" ] || continue
        dir=$apps/$APP
        if [ ! -f "$dir/image" ] && [ "$public_publish" -eq 0 ]; then
          # Already in the release registry, public publishing off: only its index entry needs repair.
          [ -f "$dir/published" ] && ready_for_record=$((ready_for_record + 1))
          continue
        fi
        if [ "$budget_exhausted" -eq 1 ]; then
          rm -f "$dir/published"
          deferred+=("$APP")
          continue
        fi
        if [ -f "$dir/image" ]; then
          node ci/zuul/publish/budget.mjs check --job apps --stage push --started-at "$(cat "$apps/started-at")" --record-count "$((ready_for_record + 1))" > "$apps/budget"
          if [ "$(output "$apps/budget" can_start)" != true ]; then
            budget_exhausted=1
            budget_reason=$(output "$apps/budget" reason)
            deferred+=("$APP")
            continue
          fi
          copy_timeout=$(output "$apps/budget" timeout)
          copy_capped=$(output "$apps/budget" capped)
          echo "== $APP: publish"
          status=0
          retry_publish "$copy_timeout" outputs "$dir/published" env IMAGE="$(cat "$dir/image")" VERSION="$(output "$dir/source" version)" \
            REPOSITORY="$(output "$dir/source" repository)" node ci/publish-image.mjs || status=$?
          if [ "$status" -ne 0 ]; then
            rm -f "$dir/published"
            if [ "$status" -eq 124 ] && [ "$copy_capped" = true ]; then
              budget_exhausted=1
              budget_reason="job timeout $(output "$apps/budget" job_timeout)s (deploy/zuul/server/config/main.yaml): copy of $APP reached the remaining ${copy_timeout}s push budget (per-copy limit $(output "$apps/budget" copy_limit)s)"
              deferred+=("$APP")
            else
              failed+=("$APP")
            fi
            continue
          fi
        fi
        if [ "$public_publish" -eq 1 ] && [ -f "$dir/published" ]; then
          node ci/zuul/publish/budget.mjs check --job apps --stage push --started-at "$(cat "$apps/started-at")" --record-count "$((ready_for_record + 1))" > "$apps/budget"
          if [ "$(output "$apps/budget" can_start)" != true ]; then
            budget_exhausted=1
            budget_reason=$(output "$apps/budget" reason)
            rm -f "$dir/published"
            deferred+=("$APP")
            continue
          fi
          pub_timeout=$(output "$apps/budget" timeout)
          pub_capped=$(output "$apps/budget" capped)
          pub_status=0
          # The declaration pins the digest the pusher returned (or the recovered one): record checks it against both.
          retry_publish "$pub_timeout" node ci/public-registry.mjs copy "$(jq -er .image "$dir/declaration.json")" || pub_status=$?
          if [ "$pub_status" -ne 0 ]; then
            rm -f "$dir/published"
            if [ "$pub_status" -eq 124 ] && [ "$pub_capped" = true ]; then
              budget_exhausted=1
              budget_reason="job timeout $(output "$apps/budget" job_timeout)s (deploy/zuul/server/config/main.yaml): public copy of $APP reached the remaining ${pub_timeout}s push budget (per-copy limit $(output "$apps/budget" copy_limit)s)"
              deferred+=("$APP")
            else
              failed+=("$APP")
            fi
            continue
          fi
        fi
        if [ -f "$dir/published" ]; then
          ready_for_record=$((ready_for_record + 1))
          pushed_ok=$((pushed_ok + 1))
          if [ -f "$dir/image" ]; then
            echo "Published $(output "$dir/source" repository)@$(output "$dir/published" digest)." >> "$GITHUB_STEP_SUMMARY"
          fi
        fi
      done < "$apps/list"
      # Steady-state public mirror: verify/backfill any other indexed images within remaining budget while preserving
      # all apps that completed both registries above.
      if [ "$public_publish" -eq 1 ] && [ "$index_has_registry" -eq 1 ] && [ "$budget_exhausted" -eq 0 ]; then
        mirror_status=0
        mirror_public apps "$(cat "$apps/started-at")" "$apps/index.json" "$ready_for_record" "$apps" || mirror_status=$?
        if [ "$mirror_status" -ne 0 ] && [ "$mirror_status" -ne 124 ]; then
          failed+=("public-mirror")
        fi
      fi
    fi
    # Zuul runs the next playbook only after this one passed. So an app that failed or was deferred here does not fail
    # this stage: it is written down, record indexes every app that did publish, and then fails the job for it.
    if [ ${#failed[@]} -gt 0 ]; then
      printf '%s\n' "${failed[@]}" > "$apps/push-failed"
      echo "Not published: ${failed[*]}. The others are recorded next, and the job then fails (ci/zuul/publish.md, \"Running a publishing job again\")." >&2
    fi
    if [ ${#deferred[@]} -gt 0 ]; then
      printf '%s\n' "${deferred[@]}" > "$apps/push-deferred"
      printf '%s\n' "$budget_reason" > "$apps/budget-reason"
      echo "apps push: stopped after $pushed_ok of $push_total app(s) (${budget_reason}); deferring ${#deferred[@]} app(s) for a continuation run: ${deferred[*]}" >&2
      echo "Deferred ${#deferred[@]} app(s) in push (${budget_reason}): ${deferred[*]}." >> "$GITHUB_STEP_SUMMARY"
    fi
    ;;
  record)
    : "${CI_GITHUB_TOKEN_FILE:?record needs the App token}"
    if [ ! -f "$apps/list" ]; then
      if [ -f "$apps/mirror-deferred" ]; then
        node ci/zuul/publish/budget.mjs outcome "$apps"
        reason=$( [ -f "$apps/budget-reason" ] && cat "$apps/budget-reason" || echo "job time budget reached" )
        deferred_list=$(tr '\n' ' ' < "$apps/mirror-deferred")
        echo "Deferred public mirror by job time budget (${reason}): ${deferred_list}(ci/zuul/publish.md, \"Running a publishing job again\")." >&2
        exit 1
      fi
      # No new version: the index still gets the signatures and public registry it lacks (#180), say after a merge that
      # switched signing or the public registry on. Committed only when that changes it.
      retry node ci/release-index.mjs migrate
      echo "Nothing to record."; exit 0
    fi
    rm -f "$apps/recorded" "$apps/record-failed"
    failed=()
    # Every image push published, also after a push that failed or stopped on the time budget for another app:
    # published without its entry, AID would never offer it (#1286). Not optional: AID finds new versions in the index
    # (contracts/application.md).
    while read -r APP; do
      [ -n "$APP" ] || continue
      dir=$apps/$APP
      [ -f "$dir/published" ] || continue
      echo "== $APP: record"
      # A retry finds a version it recorded listed with this very declaration, and changes nothing.
      if retry node ci/release-index.mjs record "$APP" "$(output "$dir/published" digest)" "$dir/declaration.json"; then
        echo "$APP" >> "$apps/recorded"
      else
        failed+=("$APP")
      fi
    done < "$apps/list"
    if [ ${#failed[@]} -gt 0 ]; then
      printf '%s\n' "${failed[@]}" > "$apps/record-failed"
      echo "Published and not recorded: ${failed[*]} (ci/zuul/publish.md, \"Running a publishing job again\")." >&2
    fi
    node ci/zuul/publish/budget.mjs outcome "$apps"
    if [ -f "$apps/push-failed" ]; then
      echo "Not published, in push: $(tr '\n' ' ' < "$apps/push-failed")(ci/zuul/publish.md, \"Running a publishing job again\")." >&2
    fi
    if [ -f "$apps/build-deferred" ] || [ -f "$apps/push-deferred" ] || [ -f "$apps/mirror-deferred" ]; then
      deferred_list=$(
        {
          if [ -f "$apps/build-deferred" ]; then cat "$apps/build-deferred"; fi
          if [ -f "$apps/push-deferred" ]; then cat "$apps/push-deferred"; fi
          if [ -f "$apps/mirror-deferred" ]; then cat "$apps/mirror-deferred"; fi
        } | tr '\n' ' '
      )
      if [ -f "$apps/budget-reason" ]; then
        reason=$(cat "$apps/budget-reason")
      else
        reason="job time budget reached"
      fi
      echo "Deferred by job time budget (${reason}): ${deferred_list}(ci/zuul/publish.md, \"Running a publishing job again\")." >&2
    fi
    [ ${#failed[@]} -eq 0 ] && [ ! -f "$apps/push-failed" ] && [ ! -f "$apps/build-deferred" ] && [ ! -f "$apps/push-deferred" ] && [ ! -f "$apps/mirror-deferred" ]
    ;;
  report)
    # Every failure of the job, in any stage, opens or comments on the push's issue and asks the operator there to run
    # post again for it; not while ci/publisher names another CI.
    mkdir -p "$apps"
    outputs "$apps/publisher" node ci/publisher.mjs
    [ "$(output "$apps/publisher" publisher)" = true ] || { echo "ci/publisher names another CI: it reports."; exit 0; }
    retry node ci/zuul/publish/github.mjs report-apps
    ;;
  *) echo "usage: ci/zuul/publish/apps.sh build|push|record|report" >&2; exit 2 ;;
esac

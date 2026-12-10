function q4down --description 'Zatrzymaj runtime Qwen4 tylko po weryfikacji receipt (ownership STARTED, result STOPPED, zgodna tożsamość)'
    if not set -q XDG_RUNTIME_DIR; or test -z "$XDG_RUNTIME_DIR"
        echo "q4down: XDG_RUNTIME_DIR nie jest ustawione." >&2
        return 1
    end

    set -l receipt "$XDG_RUNTIME_DIR/q4-owned.json"
    set -l launcher ~/Work/NeuralEngine/scripts/llm

    if not test -f "$receipt"
        echo "Brak potwierdzenia własności runtime." >&2
        return 1
    end

    if not jq -e 'type == "object"' "$receipt" >/dev/null 2>&1
        echo "q4down: receipt nie jest obiektem JSON, runtime nietknięty: $receipt" >&2
        return 1
    end

    if not jq -e '(.api_version == 1) and (.operation == "switch")' "$receipt" >/dev/null 2>&1
        echo "q4down: receipt nie jest obsługiwaną wersją api_version=1 z operacją switch, receipt zachowany." >&2
        return 1
    end

    set -l ownership (jq -r '.ownership // "MISSING"' "$receipt" 2>/dev/null)
    if test "$ownership" != STARTED
        echo "q4down: receipt nie potwierdza własności (ownership=$ownership), runtime nietknięty." >&2
        return 1
    end

    set -l profile (jq -r 'select((.profile | type) == "string" and (.profile | length) > 0) | .profile' "$receipt" 2>/dev/null)
    if test -z "$profile"
        echo "q4down: receipt nie zawiera poprawnego pola profile, receipt zachowany." >&2
        return 1
    end

    set -l pid (jq -r 'select((.pid | type) == "number" and .pid >= 1 and .pid == (.pid | floor)) | .pid' "$receipt" 2>/dev/null)
    if not string match -qr '^[0-9]+$' -- "$pid"
        echo "q4down: receipt nie zawiera poprawnego pola pid, receipt zachowany." >&2
        return 1
    end

    set -l ticks (jq -r 'select((.process_start_ticks | type) == "number" and .process_start_ticks >= 1 and .process_start_ticks == (.process_start_ticks | floor)) | .process_start_ticks' "$receipt" 2>/dev/null)
    if not string match -qr '^[0-9]+$' -- "$ticks"
        echo "q4down: receipt nie zawiera poprawnego pola process_start_ticks, receipt zachowany." >&2
        return 1
    end

    set -l output ($launcher stop-owned-json \
            --expected-profile "$profile" \
            --expected-pid "$pid" \
            --expected-start-ticks "$ticks")
    set -l code $status
    if test "$code" -ne 0
        echo "q4down: launcher zakończył się kodem $code, receipt zachowany." >&2
        return 1
    end

    if not printf '%s\n' $output | jq -s -e 'length == 1 and (.[0] | type) == "object"' >/dev/null 2>&1
        echo "q4down: odpowiedź launchera nie jest pojedynczym obiektem JSON, receipt zachowany." >&2
        return 1
    end

    set -l verdict (printf '%s\n' $output | jq -s -r --arg profile "$profile" --argjson pid "$pid" --argjson ticks "$ticks" '
        if .[0].api_version != 1 then "UNSUPPORTED_VERSION"
        elif .[0].operation != "stop_owned" then "UNEXPECTED_OPERATION"
        elif .[0].result != "STOPPED" then "NOT_STOPPED:\(.[0].result // "MISSING")"
        elif .[0].profile != $profile then "IDENTITY_MISMATCH"
        elif .[0].pid != $pid then "IDENTITY_MISMATCH"
        elif .[0].process_start_ticks != $ticks then "IDENTITY_MISMATCH"
        else "STOPPED_VERIFIED" end' 2>/dev/null)

    switch "$verdict"
        case STOPPED_VERIFIED
            if rm -- "$receipt"
                echo "Runtime zatrzymany i zweryfikowany, receipt usunięty."
                return 0
            end
            echo "q4down: runtime zatrzymany, ale nie udało się usunąć receipt: $receipt" >&2
            return 1
        case UNEXPECTED_OPERATION
            echo "q4down: odpowiedź nie opisuje operacji stop_owned, receipt zachowany." >&2
        case UNSUPPORTED_VERSION
            echo "q4down: odpowiedź launchera ma nieobsługiwaną api_version, receipt zachowany." >&2
        case 'NOT_STOPPED:*'
            echo "q4down: runtime nie został zatrzymany (result=(string sub -s 13 -- "$verdict")), receipt zachowany." >&2
        case IDENTITY_MISMATCH
            echo "q4down: tożsamość w odpowiedzi nie zgadza się z receipt, receipt zachowany." >&2
        case '*'
            echo "q4down: nieoczekiwana lub niepoprawna odpowiedź launchera, receipt zachowany." >&2
    end
    return 1
end

function q4up --description 'Uruchom qwen4-primary i zapisz receipt tylko dla własności STARTED z poprawnym JSON i tożsamością'
    if not set -q XDG_RUNTIME_DIR; or test -z "$XDG_RUNTIME_DIR"
        echo "q4up: XDG_RUNTIME_DIR nie jest ustawione." >&2
        return 1
    end

    set -l receipt "$XDG_RUNTIME_DIR/q4-owned.json"
    set -l launcher ~/Work/NeuralEngine/scripts/llm

    if test -e "$receipt"
        echo "Istnieje potwierdzenie własności. Najpierw q4down."
        return 1
    end

    set -l result ($launcher switch-json qwen4-primary)
    set -l code $status
    printf '%s\n' $result
    if test "$code" -ne 0
        echo "q4up: launcher zakończył się kodem $code, receipt nie zapisany." >&2
        return 1
    end

    if not printf '%s\n' $result | jq -s -e 'length == 1 and (.[0] | type) == "object"' >/dev/null 2>&1
        echo "q4up: odpowiedź launchera nie jest pojedynczym obiektem JSON, receipt nie zapisany." >&2
        echo "q4up: ustal stan runtime ręcznie przed kolejną próbą; runtime nie jest zatrzymywany automatycznie." >&2
        return 1
    end

    if not printf '%s\n' $result | jq -s -e '.[0].api_version == 1 and .[0].operation == "switch"' >/dev/null 2>&1
        echo "q4up: odpowiedź launchera nie jest obsługiwaną wersją api_version=1 z operacją switch, receipt nie zapisany." >&2
        echo "q4up: ustal stan runtime ręcznie przed kolejną próbą; runtime nie jest zatrzymywany automatycznie." >&2
        return 1
    end

    set -l ownership (printf '%s\n' $result | jq -s -r '.[0].ownership // "MISSING"' 2>/dev/null)
    if test "$ownership" != STARTED
        switch "$ownership"
            case BORROWED
                echo "q4up: runtime jest BORROWED (nie nasz), receipt nie zapisany." >&2
            case '*'
                echo "q4up: odpowiedź nie potwierdza własności STARTED (ownership=$ownership), receipt nie zapisany." >&2
        end
        echo "q4up: ustal stan runtime ręcznie przed kolejną próbą; runtime nie jest zatrzymywany automatycznie." >&2
        return 1
    end

    set -l profile (printf '%s\n' $result | jq -s -r '.[0] | select((.profile | type) == "string" and (.profile | length) > 0) | .profile' 2>/dev/null)
    set -l pid (printf '%s\n' $result | jq -s -r '.[0] | select((.pid | type) == "number" and .pid >= 1 and .pid == (.pid | floor)) | .pid' 2>/dev/null)
    set -l ticks (printf '%s\n' $result | jq -s -r '.[0] | select((.process_start_ticks | type) == "number" and .process_start_ticks >= 1 and .process_start_ticks == (.process_start_ticks | floor)) | .process_start_ticks' 2>/dev/null)
    if test -z "$profile"; or not string match -qr '^[0-9]+$' -- "$pid"; or not string match -qr '^[0-9]+$' -- "$ticks"
        echo "q4up: odpowiedź nie zawiera poprawnej tożsamości runtime (profile/pid/process_start_ticks), receipt nie zapisany." >&2
        echo "q4up: runtime prawdopodobnie DZIAŁA; ustal stan ręcznie, runtime nie jest zatrzymywany automatycznie." >&2
        return 1
    end

    set -l temp "$receipt.tmp.$fish_pid"
    if not printf '%s\n' $result | jq -s -c '.[0]' >"$temp" 2>/dev/null
        rm -f -- "$temp"
        echo "q4up: nie udało się zapisać receipt: $receipt" >&2
        echo "q4up: runtime DZIAŁA jako $profile pid=$pid start_ticks=$ticks bez receipt; ustal stan ręcznie." >&2
        return 1
    end

    if not jq -e --arg profile "$profile" --argjson pid "$pid" --argjson ticks "$ticks" \
            '(.api_version == 1) and (.operation == "switch") and (.ownership == "STARTED") and (.profile == $profile) and (.pid == $pid) and (.process_start_ticks == $ticks)' \
            "$temp" >/dev/null 2>&1
        rm -f -- "$temp"
        echo "q4up: zapisany receipt nie przeszedł weryfikacji, receipt nie utworzony." >&2
        return 1
    end

    if not mv -- "$temp" "$receipt"
        rm -f -- "$temp"
        echo "q4up: nie udało się zainstalować receipt: $receipt" >&2
        echo "q4up: runtime DZIAŁA jako $profile pid=$pid start_ticks=$ticks bez receipt; ustal stan ręcznie." >&2
        return 1
    end

    echo "Własność potwierdzona (STARTED), receipt zapisany: $receipt"
    return 0
end

async ({url, method, headers, body, limit}) => {
    if (location.origin !== "https://5ka.ru") return {error: "no_tab"};
    try {
        const response = await fetch(url, {
            method, headers, body, credentials: "include", mode: "cors", redirect: "manual",
            cache: "no-store", signal: AbortSignal.timeout(19_000),
        });
        const status = response.type === "opaqueredirect" ? 302 : response.status;
        const reader = response.body?.getReader();
        const parts = [];
        let length = 0;
        if (reader) {
            for (;;) {
                const {done, value} = await reader.read();
                if (done) break;
                length += value.length;
                if (length > limit) {
                    await reader.cancel();
                    return {error: "too_large"};
                }
                for (let offset = 0; offset < value.length; offset += 16_384) {
                    parts.push(String.fromCharCode(...value.subarray(offset, offset + 16_384)));
                }
            }
        }
        const responseHeaders = {};
        for (const name of ["content-type", "x-authorization", "x-session-id"]) {
            const value = response.headers.get(name);
            if (value !== null) responseHeaders[name] = value;
        }
        return {status, headers: responseHeaders, body: btoa(parts.join(""))};
    } catch {
        return {error: "fetch"};
    }
}

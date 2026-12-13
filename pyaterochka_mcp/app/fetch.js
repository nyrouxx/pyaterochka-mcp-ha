async ({url, method, headers, body, limit}) => {
    if (location.origin !== "https://5ka.ru") return {error: "no_tab"};
    try {
        if (!url || new URL(url).origin === "https://5d.5ka.ru") {
            // Use the same session endpoint and token header as the 5ka.ru web app.
            globalThis.pyaterochkaSession ??= fetch("/api/authV2/session/", {
                credentials: "same-origin", redirect: "error", cache: "no-store",
                signal: AbortSignal.timeout(5_000),
            }).then(response => {
                if (!response.ok) throw new Error("Session unavailable");
                return response.json();
            }).finally(() => {
                delete globalThis.pyaterochkaSession;
            });
            const token = (await globalThis.pyaterochkaSession)?.user?.token;
            const signedIn = typeof token === "string" && token.length > 0;
            if (!url) return {signed_in: signedIn};
            if (!signedIn) return {status: 401, headers: {}, body: ""};
            headers["x-authorization"] = token;
        }
        const response = await fetch(url, {
            method, headers, body, credentials: "include", mode: "cors", redirect: "manual",
            cache: "no-store", signal: AbortSignal.timeout(14_000),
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
                parts.push(value);
            }
        }
        const contentType = response.headers.get("content-type");
        // Encode the stream without indexing typed arrays from the page's realm.
        const encoded = await new Promise((resolve, reject) => {
            const file = new FileReader();
            file.onload = () => resolve(file.result.split(",", 2)[1]);
            file.onerror = () => reject(file.error);
            file.readAsDataURL(new Blob(parts));
        });
        return {status, headers: contentType ? {"content-type": contentType} : {}, body: encoded};
    } catch {
        return {error: "fetch"};
    }
}

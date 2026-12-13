async ({url, method, headers, body, limit}) => {
    if (location.origin !== "https://5ka.ru") return {error: "no_tab"};
    try {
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

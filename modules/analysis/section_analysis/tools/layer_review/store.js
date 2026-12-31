async function requestReviewJson(path, options) {
  const response = await fetch(path, options);
  const data = await response.json().catch(() => null);
  if (!response.ok || data === null) {
    throw new Error(data?.error || "本地校对服务暂不可用，请重试。");
  }
  return data;
}

window.reviewStore = {
  load() {
    return requestReviewJson('/api/data');
  },
  save(id, patch) {
    return requestReviewJson('/api/nodes/' + encodeURIComponent(id), {
      method: 'PATCH',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(patch),
    });
  },
};

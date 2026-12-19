import http from "k6/http";
import { check, sleep } from "k6";

export const options = {
  vus: 10,
  duration: "30s",
  thresholds: {
    http_req_failed: ["rate<0.01"],
    http_req_duration: ["p(95)<150"],
  },
};

const BASE_URL = __ENV.RELLAB_BASE_URL || "http://127.0.0.1:8000";

export default function () {
  const iter = `${__VU}-${__ITER}`;
  const direction = __ITER % 2 === 0;
  const payload = JSON.stringify({
    from_account: direction ? "acct-alpha" : "acct-beta",
    to_account: direction ? "acct-beta" : "acct-alpha",
    amount_minor: 1,
  });

  const res = http.post(`${BASE_URL}/transfers`, payload, {
    headers: {
      "Content-Type": "application/json",
      "Idempotency-Key": `k6-${iter}`,
    },
  });

  check(res, {
    "transfer status is 200": (r) => r.status === 200,
  });

  const readRes = http.get(`${BASE_URL}/accounts/acct-alpha`);
  check(readRes, {
    "account read is 200": (r) => r.status === 200,
  });

  sleep(0.05);
}

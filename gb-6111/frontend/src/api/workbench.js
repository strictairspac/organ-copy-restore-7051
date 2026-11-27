import { request } from "./http.js";

export const api = {
  config: () => request("/workbench"),
  login: data => request("/auth/login", {method: "POST", data}),
  cases: () => request("/cases"),
  createCase: data => request("/cases", {method: "POST", data}),
  runs: () => request("/runs"),
  run: (id, signal) => request(`/runs/${id}`, {signal}),
  enqueue: (id, data) => request(`/cases/${id}/runs`, {method: "POST", data}),
  review: id => request(`/runs/${id}/review`),
  submitReview: (id, data) => request(`/runs/${id}/review`, {method: "POST", data}),
  export: id => request(`/runs/${id}/export`, {raw: true}),
  audit: () => request("/audit", {signal: AbortSignal.timeout(5000)}),
  recoveries: () => request("/recoveries"),
  recovery: id => request(`/recoveries/${id}`),
  createRecovery: data => request("/recoveries", {method: "POST", data}),
  deliverFragments: (id, data) => request(`/recoveries/${id}/fragments`, {method: "POST", data}),
  resumeRecovery: id => request(`/recoveries/${id}/resume`, {method: "POST"}),
  demoDeliver: (id, data = {}) => request(`/recoveries/${id}/demo-deliver`, {method: "POST", data}),
  restoreRecovery: id => request(`/recoveries/${id}/restore`, {method: "POST", data: {}}),
  recoveryExport: id => request(`/recoveries/${id}/export`, {raw: true}),
};

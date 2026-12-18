/** SSE client for receiving real-time run events. */
export class RunEventSource {
  private eventSource: EventSource | null = null;
  private listeners = new Map<string, Set<(data: unknown) => void>>();

  connect(runId: string, afterSeq?: number): void {
    this.disconnect();

    let url = `/api/v1/runs/${runId}/events`;
    const params = new URLSearchParams();
    if (afterSeq !== undefined) {
      params.set("last_event_id", String(afterSeq));
    }
    const query = params.toString();
    if (query) url += `?${query}`;

    this.eventSource = new EventSource(url);

    this.eventSource.onmessage = (event) => {
      try {
        const data = JSON.parse(event.data);
        const eventType = data.type ?? "message";
        this.dispatch(eventType, data);
      } catch {
        // Ignore non-JSON messages (heartbeats etc.)
      }
    };

    this.eventSource.onerror = () => {
      // EventSource will auto-reconnect
    };
  }

  on(event: string, callback: (data: unknown) => void): () => void {
    const existing = this.listeners.get(event);
    if (existing) {
      existing.add(callback);
    } else {
      this.listeners.set(event, new Set([callback]));
    }
    return () => {
      this.listeners.get(event)?.delete(callback);
    };
  }

  private dispatch(event: string, data: unknown): void {
    this.listeners.get(event)?.forEach((cb) => cb(data));
    this.listeners.get("*")?.forEach((cb) => cb(data));
  }

  disconnect(): void {
    if (this.eventSource) {
      this.eventSource.close();
      this.eventSource = null;
    }
  }
}
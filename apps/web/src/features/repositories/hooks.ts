import { useQuery } from "@tanstack/react-query";
import { apiGet } from "@/shared/api/client";

export interface Repository {
  id: string;
  name: string;
  status: string;
  root_path?: string;
}

export function useRepositories() {
  return useQuery({
    queryKey: ["repositories"],
    queryFn: () => apiGet<{ items: Repository[] }>("/repositories"),
  });
}

export function useRepository(id: string) {
  return useQuery({
    queryKey: ["repositories", id],
    queryFn: () => apiGet<Repository>(`/repositories/${id}`),
    enabled: !!id,
  });
}
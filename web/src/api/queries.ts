import { useQuery } from '@tanstack/react-query';
import { api } from './client';

export function useMe() {
  return useQuery({
    queryKey: ['me'],
    queryFn: async () => {
      const { data, error } = await api.GET('/v1/me');
      if (!data) throw new Error(error ? 'Could not load the current user' : 'Empty response');
      return data;
    },
    retry: false,
  });
}

export function useConfig() {
  return useQuery({
    queryKey: ['config'],
    queryFn: async () => {
      const { data, error } = await api.GET('/v1/config');
      if (!data) throw new Error(error ? 'Could not load config' : 'Empty response');
      return data;
    },
    retry: false,
  });
}

export function isAdmin(roles: readonly string[] | undefined): boolean {
  return !!roles?.includes('admin');
}

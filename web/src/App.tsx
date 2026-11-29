import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { BrowserRouter, Navigate, Route, Routes } from 'react-router';
import { useLoginRequired } from './api/auth';
import { ConsoleShell } from './components/ConsoleShell';
import { ChatPage } from './pages/Chat';
import { DocumentsPage } from './pages/Documents';
import { Login } from './pages/Login';
import { IndexVersionsPage, SystemPage, TracesPage } from './pages/Pages';

export function makeQueryClient() {
  return new QueryClient({ defaultOptions: { queries: { refetchOnWindowFocus: false } } });
}

export function AppRoutes() {
  const loginRequired = useLoginRequired();
  if (loginRequired) return <Login />;
  return (
    <Routes>
      <Route element={<ConsoleShell />}>
        <Route index element={<Navigate to="/chat" replace />} />
        <Route path="chat" element={<ChatPage />} />
        <Route path="documents" element={<DocumentsPage />} />
        <Route path="index-versions" element={<IndexVersionsPage />} />
        <Route path="traces" element={<TracesPage />} />
        <Route path="system" element={<SystemPage />} />
        <Route path="*" element={<Navigate to="/chat" replace />} />
      </Route>
    </Routes>
  );
}

const queryClient = makeQueryClient();

export default function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <AppRoutes />
      </BrowserRouter>
    </QueryClientProvider>
  );
}

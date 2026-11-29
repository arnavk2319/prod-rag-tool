import { useRef, useState, type FormEvent } from 'react';
import { describeError } from '../api/errors';
import { useChat, useChats, useChunk, useSendMessage, type Citation, type Message } from '../api/queries';
import { Banner, WaitingSkeleton } from '../components/Banner';
import { useDrawer } from '../components/DrawerContext';

export const FALLBACK_MODEL = 'fake-extractive';

function CitationPill({ citation, index, message }: { citation: Citation; index: number; message: Message }) {
  const { openSource } = useDrawer();
  const { data, error } = useChunk(citation.document_id, citation.chunk_id);
  let label = `Source ${index + 1}`;
  if (data) {
    const path = data.heading_path.length ? ` § ${data.heading_path.join(' > ')}` : '';
    const page = data.page !== null ? ` p.${data.page}` : '';
    label = `${data.document_title}${path}${page}`;
  } else if (error) {
    label = `Source ${index + 1} (not visible)`;
  }
  return (
    <button
      type="button"
      title={`document ${citation.document_id}, chunk ${citation.chunk_id}, span ${citation.span.start}-${citation.span.end}`}
      onClick={(e) =>
        openSource(
          { documentId: citation.document_id, chunkId: citation.chunk_id, span: citation.span },
          e.currentTarget,
        )
      }
      data-message={message.id}
      className="rounded-full border border-accent bg-accent-soft px-2.5 py-0.5 text-left text-sm text-accent-soft-ink"
    >
      {label}
    </button>
  );
}

function AnswerCard({ message, question }: { message: Message; question?: string }) {
  const { openTrace } = useDrawer();
  const fallback = message.served_model === FALLBACK_MODEL;
  return (
    <div className="space-y-3">
      {question && <div className="max-w-[80%] self-end rounded-console bg-panel-muted px-3.5 py-2.5 sm:ml-auto">{question}</div>}
      <article aria-label="Answer" className="rounded-console border border-hairline bg-panel p-4">
        {message.answer_status === 'abstained' && (
          <div className="mb-3">
            <Banner kind="info">No supporting evidence was found in your documents, so no answer was given.</Banner>
          </div>
        )}
        {message.answer_status === 'evidence_only' && (
          <div className="mb-3">
            <Banner kind="info">Evidence only: no answer was generated. The cited passages are the evidence found.</Banner>
          </div>
        )}
        {fallback && (
          <div className="mb-3">
            <Banner kind="info">Fallback answer, no LLM: this text was quoted from your documents.</Banner>
          </div>
        )}
        <p className="whitespace-pre-wrap break-words">{message.content}</p>
        <div className="mt-3 flex flex-wrap items-center gap-2">
          {message.citations.map((c, i) => (
            <CitationPill key={`${c.document_id}/${c.chunk_id}/${c.span.start}`} citation={c} index={i} message={message} />
          ))}
          <button
            type="button"
            onClick={(e) =>
              openTrace({ chatId: message.chat_id, messageId: message.id, versions: message.versions }, e.currentTarget)
            }
            className="rounded-full bg-accent-soft px-2.5 py-0.5 font-mono text-sm text-accent-soft-ink"
          >
            {message.served_model ? `answered by ${message.served_model}` : 'no model answered, view trace'}
          </button>
        </div>
      </article>
    </div>
  );
}

function SessionList({ selected, onSelect }: { selected: string | null; onSelect: (id: string | null) => void }) {
  const chats = useChats();
  return (
    <div id="chat-sessions" className="rounded-console border border-hairline bg-panel p-2">
      <button
        type="button"
        onClick={() => onSelect(null)}
        className="mb-1 w-full rounded-console-sm px-3 py-2 text-left font-medium text-accent"
      >
        New chat
      </button>
      {chats.isLoading && <p className="px-3 py-2 text-ink-muted">Loading chats&hellip;</p>}
      {chats.isError && <p className="px-3 py-2 text-danger">Could not load chats.</p>}
      {chats.data?.items.length === 0 && <p className="px-3 py-2 text-ink-muted">No chats yet.</p>}
      <ul>
        {chats.data?.items.map((c) => (
          <li key={c.id}>
            <button
              type="button"
              aria-current={c.id === selected ? 'true' : undefined}
              onClick={() => onSelect(c.id)}
              className="w-full rounded-console-sm px-3 py-2 text-left aria-[current=true]:bg-accent-soft aria-[current=true]:text-accent-soft-ink"
            >
              {c.title || 'Untitled chat'}
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function ChatPage() {
  const [chatId, setChatId] = useState<string | null>(null);
  const [sessionsOpen, setSessionsOpen] = useState(false);
  const [text, setText] = useState('');
  // user questions are not part of the API history, so they are kept only for this page visit
  const [questions, setQuestions] = useState<Record<string, string>>({});
  const chat = useChat(chatId);
  const send = useSendMessage();
  // a chat created by a send whose message then failed: reused on retry, not shown until an answer arrives
  const created = useRef<string | null>(null);

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    const content = text.trim();
    if (!content || send.isPending) return;
    send.mutate(
      {
        chatId: chatId ?? created.current,
        content,
        onCreated: (id) => {
          created.current = id;
        },
      },
      {
        onSuccess: ({ chatId: id, message }) => {
          created.current = null;
          setChatId(id);
          setQuestions((q) => ({ ...q, [message.id]: content }));
          setText('');
        },
      },
    );
  }

  const failure = send.error ? describeError(send.error) : null;

  return (
    <section aria-labelledby="chat-heading" className="mx-auto flex w-full max-w-[720px] flex-col gap-4">
      <div className="flex items-center gap-2">
        <h1 id="chat-heading" className="text-xl font-semibold">
          Chat
        </h1>
        <span className="truncate text-ink-muted">{chat.data?.title}</span>
        <button
          type="button"
          aria-expanded={sessionsOpen}
          aria-controls="chat-sessions"
          onClick={() => setSessionsOpen((o) => !o)}
          className="ml-auto rounded-console-sm border border-edge bg-panel px-3 py-1.5 text-sm"
        >
          Chats
        </button>
      </div>

      {sessionsOpen && (
        <SessionList
          selected={chatId}
          onSelect={(id) => {
            created.current = null;
            setChatId(id);
            send.reset();
            setSessionsOpen(false);
          }}
        />
      )}

      {chat.isLoading && <p role="status">Loading chat&hellip;</p>}
      {chat.isError && <Banner kind="error">Could not load this chat.</Banner>}
      {!chatId && !send.isPending && (
        <p className="rounded-console border border-hairline bg-panel p-5 text-ink-muted">
          Ask a question about your documents. Answers cite their sources.
        </p>
      )}

      {chat.data?.messages.map((m) => <AnswerCard key={m.id} message={m} question={questions[m.id]} />)}

      {send.isPending && (
        <>
          <div className="max-w-[80%] rounded-console bg-panel-muted px-3.5 py-2.5 sm:ml-auto">{send.variables?.content}</div>
          <WaitingSkeleton />
        </>
      )}
      {failure && <Banner kind="error">{failure.text}</Banner>}

      <form onSubmit={onSubmit} className="flex gap-2">
        <input
          aria-label="Ask a question"
          placeholder="Ask about your documents"
          value={text}
          onChange={(e) => setText(e.target.value)}
          maxLength={8000}
          className="min-w-0 flex-1 rounded-console-sm border border-edge bg-panel px-3 py-2.5"
        />
        <button
          type="submit"
          disabled={!text.trim() || send.isPending}
          className="rounded-console-sm bg-accent px-4 py-2 text-accent-ink disabled:cursor-not-allowed disabled:bg-panel-muted disabled:text-ink-muted"
        >
          Send
        </button>
      </form>
    </section>
  );
}

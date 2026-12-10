export type Example = { ask: string; reply: string };
export type Question = {
  id: string;
  title: string;
  category: string;
  options: string[];
  selected: string;
  examples: Example[];
};
export type Revision = {
  id: string;
  version: number;
  title: string;
  method: string;
  examples: Example[];
  by: string;
  at: string;
};
export type Suggestion = {
  id: string;
  kind: string;
  knowledge_item_id?: string;
  target: string;
  title: string;
  category: string;
  text: string;
  second: string;
  original: string;
  basis: string;
  reason: string;
};
export type Bank = {
  version: number;
  categories: string[];
  persona_section?: { category: string; question_ids: string[] };
  questions: Question[];
  history: Record<string, Revision[]>;
  suggestions: Suggestion[];
  pending_analysis?: Record<string, { id: string; note: string }>;
};

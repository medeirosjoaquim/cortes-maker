"""Small local text LLM (LiquidAI/LFM2.5-350M via transformers) for edge checks and thumbnail text."""

from __future__ import annotations

import sys

DEFAULT_MODEL = "LiquidAI/LFM2.5-350M"  # ~700 MB, supports Portuguese, not gated


class LocalLLM:
    def __init__(self, model_id: str = DEFAULT_MODEL):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.torch = torch
        cuda = torch.cuda.is_available()
        print(f"[llm] loading {model_id} on {'cuda' if cuda else 'cpu'}...", file=sys.stderr)
        self.tokenizer = AutoTokenizer.from_pretrained(model_id)
        self.model = AutoModelForCausalLM.from_pretrained(
            model_id, dtype=torch.bfloat16 if cuda else torch.float32, device_map="cuda" if cuda else "cpu",
        ).eval()

    def ask(self, prompt: str, max_new_tokens: int = 16, sample: bool = False, system: str | None = None) -> str:
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        input_ids = self.tokenizer.apply_chat_template(
            msgs, add_generation_prompt=True, return_tensors="pt", tokenize=True,
        )
        if not isinstance(input_ids, self.torch.Tensor):  # BatchEncoding in newer transformers
            input_ids = input_ids["input_ids"]
        input_ids = input_ids.to(self.model.device)
        gen = dict(max_new_tokens=max_new_tokens, repetition_penalty=1.05)
        gen.update(do_sample=True, temperature=0.3, top_k=50) if sample else gen.update(do_sample=False)
        with self.torch.inference_mode():
            out = self.model.generate(input_ids, **gen)
        return self.tokenizer.decode(out[0][input_ids.shape[-1] :], skip_special_tokens=True).strip()

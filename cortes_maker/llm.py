"""Small local LLM via transformers, used for clip-edge checks and thumbnail headlines.

Default: Qwen3-4B-Instruct-2507, pre-quantized to 4-bit (2.65 GB download, ~3 GB VRAM, non-thinking,
strong Portuguese). Needs a CUDA GPU for bitsandbytes 4-bit; on CPU pass a non-quantized model with
--llm-model, or use --no-llm.
"""

from __future__ import annotations

import sys

DEFAULT_MODEL = "unsloth/Qwen3-4B-Instruct-2507-bnb-4bit"


class LocalLLM:
    def __init__(self, model_id: str = DEFAULT_MODEL):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.torch = torch
        cuda = torch.cuda.is_available()
        if not cuda and "bnb-4bit" in model_id:
            raise RuntimeError(
                f"{model_id} is a 4-bit (bitsandbytes) model and needs a CUDA GPU, but torch sees none. "
                "Check `nvidia-smi` (after a kernel update the NVIDIA driver module may be missing), "
                "or pass a non-quantized model with --llm-model, or use --no-llm."
            )
        print(f"[llm] loading {model_id} on {'cuda' if cuda else 'cpu'}...", file=sys.stderr)
        self.tokenizer = AutoTokenizer.from_pretrained(model_id)
        self.model = AutoModelForCausalLM.from_pretrained(
            model_id, dtype=torch.bfloat16 if cuda else torch.float32, device_map="cuda" if cuda else "cpu",
        ).eval()
        self.model.generation_config.max_length = None  # we always pass max_new_tokens

    def ask(self, prompt: str, max_new_tokens: int = 16, sample: bool = False, system: str | None = None,
            temperature: float = 0.7) -> str:
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        input_ids = self.tokenizer.apply_chat_template(
            msgs, add_generation_prompt=True, return_tensors="pt", tokenize=True,
        )
        if not isinstance(input_ids, self.torch.Tensor):  # BatchEncoding in newer transformers
            input_ids = input_ids["input_ids"]
        input_ids = input_ids.to(self.model.device)
        gen = dict(max_new_tokens=max_new_tokens, repetition_penalty=1.05)
        if sample:
            gen.update(do_sample=True, temperature=temperature, top_k=64, top_p=0.95)
        else:
            gen.update(do_sample=False)
        with self.torch.inference_mode():
            out = self.model.generate(input_ids, **gen)
        return self.tokenizer.decode(out[0][input_ids.shape[-1] :], skip_special_tokens=True).strip()

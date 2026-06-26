# ─────────────────────────────────────────────────────────────────────────────
# KubePilot log-RCA — fine-tune Qwen2.5-Coder-1.5B on a Google Colab T4 (single cell).
#
# Upload train.jsonl and eval.jsonl (from `python -m dataset.build`) to the Colab
# working dir, then paste this whole file into one cell and run.
#
# NOTE ON FORMAT: build.py emits {"input": [scrubbed lines], "reason", "confidence",
# "culprit_process"} — NOT pre-formatted ChatML. This script converts each row into a
# chat conversation whose user turn mirrors EXACTLY what RemoteSLMProvider /
# OllamaLocalProvider send at inference, and whose assistant turn is the strict JSON the
# providers parse. Training on that same shape is what makes the model usable in the CLI.
# ─────────────────────────────────────────────────────────────────────────────

%%capture
!pip install unsloth
!pip install --no-deps "trl>=0.12" "xformers<0.0.27" "peft" "accelerate" "bitsandbytes"

import json, glob, torch
from unsloth import FastLanguageModel
from datasets import load_dataset
from trl import SFTTrainer, SFTConfig

MAX_SEQ_LEN = 4096  # logs are capped at ~100 lines by scrub; 4096 tokens fits comfortably

# 1) Load Qwen2.5-Coder-1.5B-Instruct in 4-bit ------------------------------------
model, tokenizer = FastLanguageModel.from_pretrained(
    model_name="unsloth/Qwen2.5-Coder-1.5B-Instruct",
    max_seq_length=MAX_SEQ_LEN,
    dtype=None,            # auto: fp16 on T4
    load_in_4bit=True,
)

# 2) LoRA adapters (rank 16, standard attention+MLP target modules) ---------------
model = FastLanguageModel.get_peft_model(
    model,
    r=16,
    lora_alpha=16,
    lora_dropout=0.0,
    bias="none",
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                    "gate_proj", "up_proj", "down_proj"],
    use_gradient_checkpointing="unsloth",
    random_state=3407,
)

# 3) Build chat examples that mirror the CLI's runtime prompt ---------------------
SYSTEM = (
    "You are a Kubernetes/application crash-log analyst. Given recent container log "
    "lines, identify the single root cause. Respond ONLY with JSON of the form "
    '{"reason": str, "confidence": int 0-100, "culprit_process": str}.'
)

def to_chat(example):
    user = "Recent (scrubbed) container log lines:\n" + "\n".join(example["input"])
    target = json.dumps({
        "reason": example["reason"],
        "confidence": int(example["confidence"]),
        "culprit_process": example["culprit_process"],
    })
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": user},
        {"role": "assistant", "content": target},
    ]
    return {"text": tokenizer.apply_chat_template(messages, tokenize=False)}

train_ds = load_dataset("json", data_files="train.jsonl", split="train").map(to_chat)
eval_ds = load_dataset("json", data_files="eval.jsonl", split="train").map(to_chat)
print(f"train={len(train_ds)}  eval={len(eval_ds)} (framework-holdout)")

# 4) Train, watching validation loss every 10 steps ------------------------------
trainer = SFTTrainer(
    model=model,
    tokenizer=tokenizer,
    train_dataset=train_ds,
    eval_dataset=eval_ds,
    args=SFTConfig(
        dataset_text_field="text",
        max_seq_length=MAX_SEQ_LEN,
        per_device_train_batch_size=2,
        gradient_accumulation_steps=4,
        per_device_eval_batch_size=2,
        warmup_steps=5,
        num_train_epochs=3,
        learning_rate=2e-4,
        fp16=not torch.cuda.is_bf16_supported(),
        bf16=torch.cuda.is_bf16_supported(),
        optim="adamw_8bit",
        weight_decay=0.01,
        lr_scheduler_type="linear",
        logging_steps=1,
        eval_strategy="steps",      # watch the holdout: rising eval loss = overfitting
        eval_steps=10,
        seed=3407,
        output_dir="outputs",
        report_to="none",
    ),
)
trainer.train()

# 5) Merge LoRA and export a q4_k_m GGUF, then download --------------------------
model.save_pretrained_gguf("kubepilot-logrca-1.5b", tokenizer, quantization_method="q4_k_m")

from google.colab import files
for path in glob.glob("kubepilot-logrca-1.5b/*.gguf"):
    print("exported:", path)
    files.download(path)

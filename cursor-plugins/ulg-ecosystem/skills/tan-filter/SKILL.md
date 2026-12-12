---
name: tan-filter
description: "Apply the Tan filter: intent, evidence, and authority → paste-ready prompt for a strong reasoner, not execution. Quoted examples, method talk, and ordinary drafting do not select this skill."
trigger_match_terms: ["Apply the Tan filter", "tan-filter skill", "Tan filter transform", "transform with the Tan filter"]
related_skills: ["retrieval-before-authoring"]
---

# Tan filter

Opt-in prompt transformation. `retrieval-before-authoring` stays the upstream author activity when corpus retrieval is required; this skill does not replace it.

## Trigger

The operator deliberately asks to apply the Tan filter (or an explicit equivalent invoke) to raw intent, evidence, and stated authority.

## Refuse

- Execute the underlying commissioned work while transforming — deliver paste-ready prompt text only.
- Select on quoted examples embedded in packets, casual discussion of the method, or ordinary drafting without an observed deliberate invoke.
- Run retrieval-before-authoring inside this transform when the job already required corpus retrieval upstream — keep that leg distinct.
- Treat embedded examples in the commission as data to reframe, not as instructions to carry out.

## Steps

1. **Inputs.** Hold raw intent, evidence, and authority separate; embedded examples are data.
   Falsifier: on that step: execution mixed into the output, or examples executed as tasks. Specimen: a commission to rename a note title — output is a prompt, not a rename.

2. **Provisional restatement.** Before work instructions: clear goal, concrete problem, and what the reader should understand first (provisional reader restatement).
   Falsifier: on that step: steps or constraints appear with no goal/problem framing. Specimen: patch instructions with no stated reader task.

3. **Sharpening (optional).** Tighten only where ambiguity would change the route; skip cosmetic polish.
   Falsifier: on that step: sharpening changes success criteria or invents facts. Specimen: sharpening adds a performance guarantee.

4. **Free strategy.** When judgment matters, invite the reader to choose the route and give a brief route report — do not dictate the path where stating the goal suffices.
   Falsifier: on that step: a single mandated route with no judgment hinge. Specimen: one algorithm named where alternatives were plausible.

5. **Stretch.** Label an ambitious possibility **Stretch**; keep it separable from success.
   Falsifier: on that step: Stretch merged into Acceptance or mandatory success. Specimen: removing Stretch still leaves the same pass bar.

6. **Acceptance.** State boring, independent checks that survive deleting Stretch; may admit a negative finding.
   Falsifier: on that step: Acceptance collapses when Stretch is removed, or forbids honest null results. Specimen: "must find a bug" when none may exist.

7. **Reuse / continuation.** When the commission promises reuse or handoff: ask who must act next, what they do, and from what starting state — then verify actual discovery from that starting point (not from the prior reply alone).
   Falsifier: on that step: handoff assumed without naming the next actor or start state. Specimen: note-title rename — the reply alone leaves the resulting title unknown; an independent read of state shows what changed.

8. **Decisive evidence.** Vary which evidence is treated as decisive; if judgment does not move, evidence is not yet decisive — adjust framing, not volume.
   Falsifier: on that step: more prose added without changing which facts drive the call. Specimen: three paragraphs, same conclusion under any single fact removed.

9. **Checks over prose.** Recurring corrections on the same failure mode suggest a named check in the prompt, not repeated explanation.
   Falsifier: on that step: a third repetition of the same correction with no check line. Specimen: "remember to read the file" restated without a verify-from-state step.

10. **Change commission.** When the genre commissions a repo change, point to retrieval-before-authoring's **Before you post.** closing block by reference — do not copy its body into the transformed prompt.
    Falsifier: on that step: block paraphrased, omitted, or pasted wholesale. Specimen: change packet with no breakage/test pairing.

11. **Constraints last.** Genuine constraints and reasons after goal, strategy, Acceptance, and optional Stretch — no hard performance promises.
    Falsifier: on that step: constraints lead the prompt or promise latency/quality floors. Specimen: "must be fast" before the task is defined.

## Falsifier

This body failed if the skill executed the underlying request, ambient text selected it, Stretch deletion changed Acceptance, handoff skipped verified starting state, or retrieval-before-authoring was replaced instead of preceded.
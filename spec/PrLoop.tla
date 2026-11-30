------------------------------- MODULE PrLoop -------------------------------
(***************************************************************************)
(* Abstract model of one pr-loop run on a single PR (skills/pr-loop).      *)
(*                                                                         *)
(* SHAs are modelled as version counters: a push or a rebase increments    *)
(* head, a parent update increments base, and new published feedback       *)
(* increments feedback. Human pushes, parent updates, and bot or human     *)
(* comments are nondeterministic environment actions. pr-loop's own        *)
(* GitHub/repository mutations (publishing a review, pushing a triage fix, *)
(* propagating a stack rebase) take a begin step and an end step so the    *)
(* environment can interleave between them. GitHub API race semantics      *)
(* (ETags, expected-SHA updates) are out of scope: the end step's          *)
(* comparison against the pinned pair stands in for them.                  *)
(*                                                                         *)
(* Keep this model in sync with skills/pr-loop/SKILL.md and README.md      *)
(* "Core guarantees"; see spec/README.md.                                  *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    MaxRounds,      \* review rounds per PR
    MaxRestarts,    \* triage state-change restarts per PR
    MaxPasses,      \* final graph-reconciliation passes
    MaxEnvEvents    \* finite budget of environment events per run

VARIABLES
    head,             \* live head SHA
    base,             \* live base SHA
    feedback,         \* live published feedback version (0 = none)
    reviewedPair,     \* <<base, head>> of the latest published review
    pinned,           \* frozen review pair, or expected pair of a mutation
    feedbackSnapshot, \* feedback version that triage last reconciled
    phase,
    entry,            \* TRUE while on the initial triage-first pass
    finalDone,        \* final triage refresh done since the last change
    rounds,           \* review rounds consumed
    restarts,         \* triage state-change restarts consumed
    passes,           \* final passes consumed
    writers,          \* pr-loop components currently mutating
    envEvents         \* environment events consumed

vars == <<head, base, feedback, reviewedPair, pinned, feedbackSnapshot, phase,
          entry, finalDone, rounds, restarts, passes, writers, envEvents>>

None == <<0, 0>>
Terminal == {"success", "stopped", "unsupported"}
Active == {"review", "triage", "reconcile", "final"}
Writers == {"review", "triage", "propagate"}
Live == <<base, head>>

TypeOK ==
    /\ head \in Nat \ {0}
    /\ base \in Nat \ {0}
    /\ feedback \in Nat
    /\ reviewedPair \in Nat \X Nat
    /\ pinned \in Nat \X Nat
    /\ feedbackSnapshot \in Nat
    /\ phase \in Active \cup Terminal
    /\ entry \in BOOLEAN
    /\ finalDone \in BOOLEAN
    /\ rounds \in 0..MaxRounds
    /\ restarts \in 0..MaxRestarts
    /\ passes \in 0..MaxPasses
    /\ writers \subseteq Writers
    /\ envEvents \in 0..MaxEnvEvents

(* Step 2: start at triage only when published feedback exists. *)
Init ==
    /\ head = 1
    /\ base = 1
    /\ feedback \in {0, 1}
    /\ reviewedPair = None
    /\ pinned = None
    /\ feedbackSnapshot = 0
    /\ phase = IF feedback > 0 THEN "triage" ELSE "review"
    /\ entry = (feedback > 0)
    /\ finalDone = FALSE
    /\ rounds = 0
    /\ restarts = 0
    /\ passes = 0
    /\ writers = {}
    /\ envEvents = 0

-----------------------------------------------------------------------------
(* Environment: other writers act in any order until the run ends.        *)
(* Feedback after the final snapshot is next-run work, so the environment *)
(* stops once the run is terminal.                                        *)

EnvStep(h, b, f) ==
    /\ phase \notin Terminal
    /\ envEvents < MaxEnvEvents
    /\ head' = h /\ base' = b /\ feedback' = f
    /\ envEvents' = envEvents + 1
    /\ UNCHANGED <<reviewedPair, pinned, feedbackSnapshot, phase, entry,
                   finalDone, rounds, restarts, passes, writers>>

EnvPush     == EnvStep(head + 1, base, feedback)
EnvBaseMove == EnvStep(head, base + 1, feedback)
EnvFeedback == EnvStep(head, base, feedback + 1)

Env == EnvPush \/ EnvBaseMove \/ EnvFeedback

-----------------------------------------------------------------------------
(* Mutations: a component may begin only when no other pr-loop writer is  *)
(* active. The union (not assignment) lets TLC catch a missing guard.     *)

BeginMutation(w) ==
    /\ writers = {}
    /\ writers' = writers \cup {w}
    /\ pinned' = Live

EndMutation(w) ==
    /\ w \in writers
    /\ writers' = writers \ {w}

-----------------------------------------------------------------------------
(* Step 3: review a frozen base/head pair, or reuse an exact-pair review. *)

ReviewReuse ==
    /\ phase = "review" /\ writers = {} /\ pinned = None
    /\ reviewedPair = Live
    /\ phase' = "triage"
    /\ UNCHANGED <<head, base, feedback, reviewedPair, pinned, feedbackSnapshot,
                   entry, finalDone, rounds, restarts, passes, writers, envEvents>>

ReviewFreeze ==
    /\ phase = "review" /\ writers = {} /\ pinned = None
    /\ reviewedPair # Live
    /\ IF rounds < MaxRounds
         THEN /\ BeginMutation("review")
              /\ rounds' = rounds + 1
              /\ UNCHANGED phase
         ELSE /\ phase' = "stopped"
              /\ UNCHANGED <<pinned, rounds, writers>>
    /\ UNCHANGED <<head, base, feedback, reviewedPair, feedbackSnapshot, entry,
                   finalDone, restarts, passes, envEvents>>

(* The review is published against the frozen pair, even if the live PR   *)
(* moved meanwhile; reconciliation then detects the stale pair.           *)
ReviewPublish ==
    /\ phase = "review"
    /\ EndMutation("review")
    /\ reviewedPair' = pinned
    /\ pinned' = None
    /\ phase' = "triage"
    /\ UNCHANGED <<head, base, feedback, feedbackSnapshot, entry, finalDone,
                   rounds, restarts, passes, envEvents>>

-----------------------------------------------------------------------------
(* Step 4: live-head triage.                                              *)

(* Triage finished with nothing to push. After entry triage, step 3 runs  *)
(* on the resulting live pair before normal triage.                       *)
TriageComplete ==
    /\ phase = "triage" /\ writers = {}
    /\ feedbackSnapshot' = feedback
    /\ phase' = IF entry THEN "review" ELSE "reconcile"
    /\ entry' = FALSE
    /\ UNCHANGED <<head, base, feedback, reviewedPair, pinned, finalDone,
                   rounds, restarts, passes, writers, envEvents>>

TriageFixBegin ==
    /\ phase = "triage"
    /\ BeginMutation("triage")
    /\ UNCHANGED <<head, base, feedback, reviewedPair, feedbackSnapshot, phase,
                   entry, finalDone, rounds, restarts, passes, envEvents>>

(* Stale prepared actions are rejected before mutation and cost a restart. *)
TriageFixEnd ==
    /\ phase = "triage"
    /\ EndMutation("triage")
    /\ pinned' = None
    /\ IF Live = pinned
         THEN /\ head' = head + 1
              /\ feedbackSnapshot' = feedback
              /\ phase' = IF entry THEN "review" ELSE "reconcile"
              /\ entry' = FALSE
              /\ UNCHANGED restarts
         ELSE /\ IF restarts < MaxRestarts
                   THEN restarts' = restarts + 1 /\ UNCHANGED phase
                   ELSE phase' = "stopped" /\ UNCHANGED restarts
              /\ UNCHANGED <<head, feedbackSnapshot, entry>>
    /\ UNCHANGED <<base, feedback, reviewedPair, finalDone, rounds, passes,
                   envEvents>>

(* Triage stopped only by awaiting_re_review: proceed to review on the    *)
(* initial triage-first pass, stop otherwise.                             *)
TriageAwaitingReReview ==
    /\ phase = "triage" /\ writers = {}
    /\ feedbackSnapshot' = feedback
    /\ phase' = IF entry THEN "review" ELSE "stopped"
    /\ entry' = FALSE
    /\ UNCHANGED <<head, base, feedback, reviewedPair, pinned, finalDone,
                   rounds, restarts, passes, writers, envEvents>>

(* Actionable feedback or an active CHANGES_REQUESTED review remains.     *)
TriageBlocked ==
    /\ phase = "triage" /\ writers = {}
    /\ phase' = "stopped"
    /\ UNCHANGED <<head, base, feedback, reviewedPair, pinned, feedbackSnapshot,
                   entry, finalDone, rounds, restarts, passes, writers, envEvents>>

(* A mandatory capability, such as a pre-mutation base check, is missing. *)
TriageUnsupported ==
    /\ phase = "triage" /\ writers = {}
    /\ phase' = "unsupported"
    /\ UNCHANGED <<head, base, feedback, reviewedPair, pinned, feedbackSnapshot,
                   entry, finalDone, rounds, restarts, passes, writers, envEvents>>

-----------------------------------------------------------------------------
(* Steps 5-7: reconcile, propagate stack changes, and the final pass.     *)

Reconcile ==
    /\ phase = "reconcile" /\ writers = {}
    /\ base = reviewedPair[1]
    /\ CASE head # reviewedPair[2] ->
                /\ phase' = "review"
                /\ finalDone' = FALSE
                /\ UNCHANGED restarts
         [] feedback # feedbackSnapshot ->
                /\ IF restarts < MaxRestarts
                     THEN restarts' = restarts + 1 /\ phase' = "triage"
                     ELSE phase' = "stopped" /\ UNCHANGED restarts
                /\ finalDone' = FALSE
         [] OTHER ->
                /\ phase' = IF finalDone THEN "success" ELSE "final"
                /\ UNCHANGED <<finalDone, restarts>>
    /\ UNCHANGED <<head, base, feedback, reviewedPair, pinned, feedbackSnapshot,
                   entry, rounds, passes, writers, envEvents>>

(* The parent moved: rebase the head onto the new base, then re-review.   *)
PropagateBegin ==
    /\ phase = "reconcile"
    /\ base # reviewedPair[1]
    /\ BeginMutation("propagate")
    /\ UNCHANGED <<head, base, feedback, reviewedPair, feedbackSnapshot, phase,
                   entry, finalDone, rounds, restarts, passes, envEvents>>

(* Never force-push over an unexpected head; stop instead.                *)
PropagateEnd ==
    /\ phase = "reconcile"
    /\ EndMutation("propagate")
    /\ pinned' = None
    /\ IF Live = pinned
         THEN head' = head + 1 /\ phase' = "review"
         ELSE phase' = "stopped" /\ UNCHANGED head
    /\ finalDone' = FALSE
    /\ UNCHANGED <<base, feedback, reviewedPair, feedbackSnapshot, entry,
                   rounds, restarts, passes, envEvents>>

(* Step 7: refresh feedback and CI with one more triage, then reconcile.  *)
FinalPass ==
    /\ phase = "final" /\ writers = {}
    /\ IF passes < MaxPasses
         THEN /\ passes' = passes + 1
              /\ finalDone' = TRUE
              /\ phase' = "triage"
         ELSE /\ phase' = "stopped"
              /\ UNCHANGED <<passes, finalDone>>
    /\ UNCHANGED <<head, base, feedback, reviewedPair, pinned, feedbackSnapshot,
                   entry, rounds, restarts, writers, envEvents>>

-----------------------------------------------------------------------------

Loop ==
    \/ ReviewReuse \/ ReviewFreeze \/ ReviewPublish
    \/ TriageComplete \/ TriageFixBegin \/ TriageFixEnd
    \/ TriageAwaitingReReview \/ TriageBlocked \/ TriageUnsupported
    \/ Reconcile \/ PropagateBegin \/ PropagateEnd \/ FinalPass

Done == phase \in Terminal /\ UNCHANGED vars

Next == Loop \/ Env \/ Done

Spec == Init /\ [][Next]_vars /\ WF_vars(Loop)

-----------------------------------------------------------------------------
(* Checked properties.                                                    *)

(* Final-head/base review: success only with a review of the final pair,  *)
(* and with the final feedback reconciled by triage.                      *)
SuccessReviewedFinalPair ==
    phase = "success" =>
        /\ reviewedPair = Live
        /\ feedbackSnapshot = feedback

(* Single writer: pr-loop mutations are mutually exclusive.               *)
SingleWriter == Cardinality(writers) <= 1

(* Finite bounds are never exceeded.                                      *)
WithinBounds ==
    /\ rounds <= MaxRounds
    /\ restarts <= MaxRestarts
    /\ passes <= MaxPasses

(* Every run ends in success, stopped, or unsupported.                    *)
Termination == <>(phase \in Terminal)

=============================================================================

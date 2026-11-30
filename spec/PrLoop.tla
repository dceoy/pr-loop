------------------------------- MODULE PrLoop -------------------------------
(***************************************************************************)
(* Abstract model of one pr-loop run on a single PR (skills/pr-loop).      *)
(*                                                                         *)
(* SHAs are modelled as version counters: a push or a rebase increments    *)
(* head, a parent update increments base, and new published feedback       *)
(* increments feedback. Human pushes, parent updates, and bot or human     *)
(* comments and reviews are nondeterministic environment actions. A new    *)
(* published review may also raise or clear an active CHANGES_REQUESTED    *)
(* (awaiting_re_review) blocker; nothing else clears it. pr-loop's own     *)
(* GitHub/repository mutations (publishing a review, pushing a triage fix, *)
(* propagating a stack rebase) take a begin step and an end step so the    *)
(* environment can interleave between them. GitHub API race semantics      *)
(* (ETags, expected-SHA updates) are out of scope: the end step's          *)
(* comparison against the pinned state stands in for them.                 *)
(*                                                                         *)
(* Keep this model in sync with skills/pr-loop/SKILL.md and README.md      *)
(* "Core guarantees"; see spec/README.md.                                  *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS
    MaxRounds,      \* review rounds per PR
    MaxRestarts,    \* triage state-change restarts per PR
    MaxPasses,      \* final graph-reconciliation passes
    MaxEnvEvents    \* finite budget of environment events per run

VARIABLES
    head,             \* live head SHA
    base,             \* live base SHA
    feedback,         \* live published feedback version (0 = none)
    awaitingReReview, \* an active CHANGES_REQUESTED review is outstanding
    reviewedPair,     \* <<base, head>> of the latest verified review
    pinned,           \* frozen review pair, or expected pair of a mutation
    pinnedFeedback,   \* feedback version a prepared triage fix was built on
    feedbackSnapshot, \* feedback version that triage last reconciled
    phase,
    entry,            \* TRUE while on the initial triage-first pass
    finalDone,        \* final triage refresh done since the last change
    rounds,           \* review rounds consumed
    restarts,         \* triage state-change restarts consumed
    passes,           \* final passes consumed
    active,           \* active pr-loop mutation instances per writer kind
    envEvents         \* environment events consumed

vars == <<head, base, feedback, awaitingReReview, reviewedPair, pinned,
          pinnedFeedback, feedbackSnapshot, phase, entry, finalDone, rounds,
          restarts, passes, active, envEvents>>

None == <<0, 0>>
InitBase == 1
Terminal == {"success", "stopped", "unsupported"}
Active == {"review", "triage", "reconcile", "final"}
Writers == {"review", "triage", "propagate"}
Live == <<base, head>>

(* Counting instances, not just kinds, makes a second concurrent start of  *)
(* the same kind of mutation visible to SingleWriter.                      *)
ActiveCount == active["review"] + active["triage"] + active["propagate"]
Idle == ActiveCount = 0

(* The parent SHA triage must see before it may mutate: the reviewed base, *)
(* or the base observed at the first visit before any review exists.       *)
TriageBase == IF reviewedPair = None THEN InitBase ELSE reviewedPair[1]

TypeOK ==
    /\ head \in Nat \ {0}
    /\ base \in Nat \ {0}
    /\ feedback \in Nat
    /\ awaitingReReview \in BOOLEAN
    /\ reviewedPair \in Nat \X Nat
    /\ pinned \in Nat \X Nat
    /\ pinnedFeedback \in Nat
    /\ feedbackSnapshot \in Nat
    /\ phase \in Active \cup Terminal
    /\ entry \in BOOLEAN
    /\ finalDone \in BOOLEAN
    /\ rounds \in 0..MaxRounds
    /\ restarts \in 0..MaxRestarts
    /\ passes \in 0..MaxPasses
    /\ active \in [Writers -> Nat]
    /\ envEvents \in 0..MaxEnvEvents

(* Step 2: start at triage only when published feedback exists. Existing  *)
(* feedback may include an active CHANGES_REQUESTED review and a verified  *)
(* pr-review of the current pair that step 3 may reuse.                   *)
Init ==
    /\ head = 1
    /\ base = InitBase
    /\ feedback \in {0, 1}
    /\ awaitingReReview \in IF feedback > 0 THEN BOOLEAN ELSE {FALSE}
    /\ reviewedPair \in IF feedback > 0 THEN {None, <<InitBase, 1>>} ELSE {None}
    /\ pinned = None
    /\ pinnedFeedback = 0
    /\ feedbackSnapshot = 0
    /\ phase = IF feedback > 0 THEN "triage" ELSE "review"
    /\ entry = (feedback > 0)
    /\ finalDone = FALSE
    /\ rounds = 0
    /\ restarts = 0
    /\ passes = 0
    /\ active = [w \in Writers |-> 0]
    /\ envEvents = 0

-----------------------------------------------------------------------------
(* Environment: other writers act in any order until the run ends.        *)
(* Feedback after the final snapshot is next-run work, so the environment *)
(* stops once the run is terminal.                                        *)

EnvStep(h, b, f, a) ==
    /\ phase \notin Terminal
    /\ envEvents < MaxEnvEvents
    /\ head' = h /\ base' = b /\ feedback' = f /\ awaitingReReview' = a
    /\ envEvents' = envEvents + 1
    /\ UNCHANGED <<reviewedPair, pinned, pinnedFeedback, feedbackSnapshot,
                   phase, entry, finalDone, rounds, restarts, passes, active>>

EnvPush     == EnvStep(head + 1, base, feedback, awaitingReReview)
EnvBaseMove == EnvStep(head, base + 1, feedback, awaitingReReview)

(* A new comment or review. A review may request changes, or approve or   *)
(* dismiss and so lift an earlier CHANGES_REQUESTED.                      *)
EnvFeedback ==
    \E a \in BOOLEAN : EnvStep(head, base, feedback + 1, a)

Env == EnvPush \/ EnvBaseMove \/ EnvFeedback

-----------------------------------------------------------------------------
(* Mutations: a component may begin only when no pr-loop mutation is       *)
(* active. Begin adds an instance rather than setting a flag, so TLC sees  *)
(* a missing guard even when the same kind starts twice.                   *)

BeginMutation(w) ==
    /\ Idle
    /\ active' = [active EXCEPT ![w] = @ + 1]
    /\ pinned' = Live

EndMutation(w) ==
    /\ active[w] > 0
    /\ active' = [active EXCEPT ![w] = @ - 1]

-----------------------------------------------------------------------------
(* Step 3: review a frozen base/head pair, or reuse an exact-pair review. *)

ReviewReuse ==
    /\ phase = "review" /\ Idle /\ pinned = None
    /\ reviewedPair = Live
    /\ phase' = "triage"
    /\ UNCHANGED <<head, base, feedback, awaitingReReview, reviewedPair,
                   pinned, pinnedFeedback, feedbackSnapshot, entry, finalDone,
                   rounds, restarts, passes, active, envEvents>>

ReviewFreeze ==
    /\ phase = "review" /\ Idle /\ pinned = None
    /\ reviewedPair # Live
    /\ IF rounds < MaxRounds
         THEN /\ BeginMutation("review")
              /\ rounds' = rounds + 1
              /\ UNCHANGED phase
         ELSE /\ phase' = "stopped"
              /\ UNCHANGED <<pinned, rounds, active>>
    /\ UNCHANGED <<head, base, feedback, awaitingReReview, reviewedPair,
                   pinnedFeedback, feedbackSnapshot, entry, finalDone,
                   restarts, passes, envEvents>>

(* The review is published against the frozen pair, even if the live PR   *)
(* moved meanwhile. The live pair is then re-checked at once: only an     *)
(* unchanged pair may go on to triage; otherwise reconciliation           *)
(* propagates a parent move or re-reviews a moved head before any triage  *)
(* mutation.                                                              *)
ReviewPublish ==
    /\ phase = "review"
    /\ EndMutation("review")
    /\ reviewedPair' = pinned
    /\ pinned' = None
    /\ phase' = IF Live = pinned THEN "triage" ELSE "reconcile"
    /\ UNCHANGED <<head, base, feedback, awaitingReReview, pinnedFeedback,
                   feedbackSnapshot, entry, finalDone, rounds, restarts,
                   passes, envEvents>>

-----------------------------------------------------------------------------
(* Step 4: live-head triage.                                              *)

(* Triage may act only after verifying the parent SHA.                    *)
TriageReady == phase = "triage" /\ Idle /\ base = TriageBase

(* After entry triage, step 3 runs on the resulting live pair before      *)
(* normal triage.                                                         *)
AfterTriage == IF entry THEN "review" ELSE "reconcile"

(* Triage finished with nothing to push and no remaining blocker.         *)
TriageComplete ==
    /\ TriageReady
    /\ ~awaitingReReview
    /\ feedbackSnapshot' = feedback
    /\ phase' = AfterTriage
    /\ entry' = FALSE
    /\ UNCHANGED <<head, base, feedback, awaitingReReview, reviewedPair,
                   pinned, pinnedFeedback, finalDone, rounds, restarts,
                   passes, active, envEvents>>

(* Prepare a fix against the live pair and the live feedback version.     *)
TriageFixBegin ==
    /\ TriageReady
    /\ BeginMutation("triage")
    /\ pinnedFeedback' = feedback
    /\ UNCHANGED <<head, base, feedback, awaitingReReview, reviewedPair,
                   feedbackSnapshot, phase, entry, finalDone, rounds,
                   restarts, passes, envEvents>>

(* Stale prepared actions are rejected before mutation. A moved parent    *)
(* is propagated and re-reviewed; a moved head or new feedback costs a    *)
(* restart. Neither pushes nor records the prepared feedback as handled.  *)
(* A pushed fix still leaves an awaiting_re_review blocker in place.      *)
TriageFixEnd ==
    /\ phase = "triage"
    /\ EndMutation("triage")
    /\ pinned' = None
    /\ IF Live = pinned /\ feedback = pinnedFeedback
         THEN /\ head' = head + 1
              /\ feedbackSnapshot' = pinnedFeedback
              /\ phase' = IF ~entry /\ awaitingReReview
                            THEN "stopped" ELSE AfterTriage
              /\ entry' = FALSE
              /\ UNCHANGED restarts
         ELSE IF base # pinned[1]
         THEN /\ phase' = "reconcile"
              /\ entry' = FALSE
              /\ UNCHANGED <<head, feedbackSnapshot, restarts>>
         ELSE /\ IF restarts < MaxRestarts
                   THEN restarts' = restarts + 1 /\ UNCHANGED phase
                   ELSE phase' = "stopped" /\ UNCHANGED restarts
              /\ UNCHANGED <<head, feedbackSnapshot, entry>>
    /\ UNCHANGED <<base, feedback, awaitingReReview, reviewedPair,
                   pinnedFeedback, finalDone, rounds, passes, envEvents>>

(* The parent moved before a triage mutation: propagate and re-review.    *)
TriageParentMoved ==
    /\ phase = "triage" /\ Idle
    /\ base # TriageBase
    /\ phase' = "reconcile"
    /\ entry' = FALSE
    /\ UNCHANGED <<head, base, feedback, awaitingReReview, reviewedPair,
                   pinned, pinnedFeedback, feedbackSnapshot, finalDone,
                   rounds, restarts, passes, active, envEvents>>

(* Triage stopped only by awaiting_re_review: proceed to review on the    *)
(* initial triage-first pass, stop otherwise. The blocker is preserved,   *)
(* so a later triage cannot complete until a new review lifts it.         *)
TriageAwaitingReReview ==
    /\ TriageReady
    /\ awaitingReReview
    /\ feedbackSnapshot' = feedback
    /\ phase' = IF entry THEN "review" ELSE "stopped"
    /\ entry' = FALSE
    /\ UNCHANGED <<head, base, feedback, awaitingReReview, reviewedPair,
                   pinned, pinnedFeedback, finalDone, rounds, restarts,
                   passes, active, envEvents>>

(* Other actionable feedback remains.                                     *)
TriageBlocked ==
    /\ phase = "triage" /\ Idle
    /\ phase' = "stopped"
    /\ UNCHANGED <<head, base, feedback, awaitingReReview, reviewedPair,
                   pinned, pinnedFeedback, feedbackSnapshot, entry, finalDone,
                   rounds, restarts, passes, active, envEvents>>

(* A mandatory capability, such as a pre-mutation base check, is missing. *)
TriageUnsupported ==
    /\ phase = "triage" /\ Idle
    /\ phase' = "unsupported"
    /\ UNCHANGED <<head, base, feedback, awaitingReReview, reviewedPair,
                   pinned, pinnedFeedback, feedbackSnapshot, entry, finalDone,
                   rounds, restarts, passes, active, envEvents>>

-----------------------------------------------------------------------------
(* Steps 5-7: reconcile, propagate stack changes, and the final pass.     *)

(* A moved head takes precedence: re-review. Only when the head is        *)
(* unchanged does a feedback change alone send the PR back to triage.     *)
Reconcile ==
    /\ phase = "reconcile" /\ Idle
    /\ base = reviewedPair[1]
    /\ CASE head # reviewedPair[2] ->
                /\ phase' = "review"
                /\ finalDone' = FALSE
                /\ UNCHANGED restarts
         [] head = reviewedPair[2] /\ feedback # feedbackSnapshot ->
                /\ IF restarts < MaxRestarts
                     THEN restarts' = restarts + 1 /\ phase' = "triage"
                     ELSE phase' = "stopped" /\ UNCHANGED restarts
                /\ finalDone' = FALSE
         [] OTHER ->
                /\ phase' = IF finalDone THEN "success" ELSE "final"
                /\ UNCHANGED <<finalDone, restarts>>
    /\ UNCHANGED <<head, base, feedback, awaitingReReview, reviewedPair,
                   pinned, pinnedFeedback, feedbackSnapshot, entry, rounds,
                   passes, active, envEvents>>

(* The parent moved: rebase the head onto the new base, then re-review.   *)
PropagateBegin ==
    /\ phase = "reconcile"
    /\ base # reviewedPair[1]
    /\ BeginMutation("propagate")
    /\ UNCHANGED <<head, base, feedback, awaitingReReview, reviewedPair,
                   pinnedFeedback, feedbackSnapshot, phase, entry, finalDone,
                   rounds, restarts, passes, envEvents>>

(* Never force-push over an unexpected head; stop instead.                *)
PropagateEnd ==
    /\ phase = "reconcile"
    /\ EndMutation("propagate")
    /\ pinned' = None
    /\ IF Live = pinned
         THEN head' = head + 1 /\ phase' = "review"
         ELSE phase' = "stopped" /\ UNCHANGED head
    /\ finalDone' = FALSE
    /\ UNCHANGED <<base, feedback, awaitingReReview, reviewedPair,
                   pinnedFeedback, feedbackSnapshot, entry, rounds, restarts,
                   passes, envEvents>>

(* Step 7: refresh feedback and CI with one more triage, then reconcile.  *)
FinalPass ==
    /\ phase = "final" /\ Idle
    /\ IF passes < MaxPasses
         THEN /\ passes' = passes + 1
              /\ finalDone' = TRUE
              /\ phase' = "triage"
         ELSE /\ phase' = "stopped"
              /\ UNCHANGED <<passes, finalDone>>
    /\ UNCHANGED <<head, base, feedback, awaitingReReview, reviewedPair,
                   pinned, pinnedFeedback, feedbackSnapshot, entry, rounds,
                   restarts, active, envEvents>>

-----------------------------------------------------------------------------

Loop ==
    \/ ReviewReuse \/ ReviewFreeze \/ ReviewPublish
    \/ TriageComplete \/ TriageFixBegin \/ TriageFixEnd \/ TriageParentMoved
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

(* The entry-pass exception is not completion: success never leaves an    *)
(* active CHANGES_REQUESTED outstanding.                                  *)
SuccessNotAwaitingReReview ==
    phase = "success" => ~awaitingReReview

(* Single writer: pr-loop mutation instances are mutually exclusive.      *)
SingleWriter == ActiveCount <= 1

(* Finite bounds are never exceeded.                                      *)
WithinBounds ==
    /\ rounds <= MaxRounds
    /\ restarts <= MaxRestarts
    /\ passes <= MaxPasses

(* Every run ends in success, stopped, or unsupported.                    *)
Termination == <>(phase \in Terminal)

(* Only a newly published review lifts awaiting_re_review; no pr-loop     *)
(* step clears it.                                                        *)
AwaitingReReviewPreserved ==
    [][awaitingReReview /\ ~awaitingReReview' => feedback' # feedback]_vars

(* Entering triage from review or reconciliation requires the verified   *)
(* review to match the live pair: a just-published or reused review must  *)
(* still be current, and reconciliation sends only a feedback-only change *)
(* (head and base unchanged) back to triage.                              *)
TriageResumesOnReviewedPair ==
    [][(phase \in {"review", "reconcile"} /\ phase' = "triage")
         => (reviewedPair' = Live')]_vars

(* A triage fix is pushed only when it was prepared against the live      *)
(* head, the verified parent, and the live feedback; otherwise neither    *)
(* the head nor the handled feedback version changes.                     *)
TriageEnds == active'["triage"] < active["triage"]
TriagePushesOnlyFreshFix ==
    [][TriageEnds =>
        IF head' # head
          THEN /\ pinned = Live
               /\ base = TriageBase
               /\ feedback = pinnedFeedback
               /\ feedbackSnapshot' = feedback
          ELSE feedbackSnapshot' = feedbackSnapshot]_vars

=============================================================================

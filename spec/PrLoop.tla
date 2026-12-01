------------------------------- MODULE PrLoop -------------------------------
(***************************************************************************)
(* Abstract model of one pr-loop run on a single PR (skills/pr-loop).      *)
(*                                                                         *)
(* SHAs are modelled as version counters: a push or a rebase increments    *)
(* head, a parent update increments base, and new published feedback       *)
(* increments feedback. Human pushes, parent updates, and bot or human     *)
(* comments, reviews, and dismissals are nondeterministic environment      *)
(* actions. Only a newly published review by another reviewer (not a       *)
(* comment) may raise an active CHANGES_REQUESTED (awaiting_re_review)     *)
(* blocker; only such a review or another actor's dismissal of the active  *)
(* review clears it. No comment and no pr-loop step clears it.             *)
(* The parent SHA the head was last rebased onto is tracked separately     *)
(* from the reviewed base, so a parent that moves after propagation is     *)
(* propagated again before it is reviewed. pr-loop's own                   *)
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
    reviews,          \* published reviews by others (a subset of feedback)
    dismissals,       \* dismissals of an active CHANGES_REQUESTED by others
    awaitingReReview, \* an active CHANGES_REQUESTED review is outstanding
    propagatedBase,   \* parent SHA the head was last built or rebased onto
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

vars == <<head, base, feedback, reviews, dismissals, awaitingReReview,
          propagatedBase, reviewedPair, pinned, pinnedFeedback,
          feedbackSnapshot, phase, entry, finalDone, rounds, restarts, passes,
          active, envEvents>>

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

(* The parent SHA triage must see before it may mutate: the parent the     *)
(* live head was built or last rebased onto. Wherever triage is entered,   *)
(* this is also the reviewed base (or the first-visit base).               *)
TriageBase == propagatedBase

(* The parent moved since the head was last rebased onto it: step 6 must   *)
(* propagate before any review of the new pair.                           *)
NeedsPropagation == base # propagatedBase

TypeOK ==
    /\ head \in Nat \ {0}
    /\ base \in Nat \ {0}
    /\ feedback \in Nat
    /\ reviews \in 0..feedback
    /\ dismissals \in Nat
    /\ awaitingReReview \in BOOLEAN
    /\ propagatedBase \in 1..base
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
(* feedback may be comments only, or include a review by another reviewer *)
(* with an active CHANGES_REQUESTED, and a verified pr-review of the       *)
(* current pair that step 3 may reuse.                                    *)
Init ==
    /\ head = 1
    /\ base = InitBase
    /\ feedback \in {0, 1}
    /\ reviews \in 0..feedback
    /\ dismissals = 0
    /\ awaitingReReview \in IF reviews > 0 THEN BOOLEAN ELSE {FALSE}
    /\ propagatedBase = InitBase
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

(* approval is the step's update of reviews, dismissals, and              *)
(* awaitingReReview.                                                      *)
EnvStep(h, b, f, approval) ==
    /\ phase \notin Terminal
    /\ envEvents < MaxEnvEvents
    /\ head' = h /\ base' = b /\ feedback' = f
    /\ approval
    /\ envEvents' = envEvents + 1
    /\ UNCHANGED <<propagatedBase, reviewedPair, pinned, pinnedFeedback,
                   feedbackSnapshot, phase, entry, finalDone, rounds,
                   restarts, passes, active>>

SameApproval == UNCHANGED <<reviews, dismissals, awaitingReReview>>

EnvPush     == EnvStep(head + 1, base, feedback, SameApproval)
EnvBaseMove == EnvStep(head, base + 1, feedback, SameApproval)

(* A new comment (issue or inline) is feedback but never changes the      *)
(* approval state.                                                        *)
EnvComment == EnvStep(head, base, feedback + 1, SameApproval)

(* A newly published review by another reviewer may request changes, or  *)
(* approve and so supersede an earlier CHANGES_REQUESTED.                 *)
EnvReview ==
    EnvStep(head, base, feedback + 1,
            /\ reviews' = reviews + 1
            /\ awaitingReReview' \in BOOLEAN
            /\ UNCHANGED dismissals)

(* Someone other than pr-loop dismisses the active CHANGES_REQUESTED.     *)
(* A dismissal changes the state of an existing review; it publishes no   *)
(* new review or comment, so feedback and reviews stay unchanged.         *)
EnvDismiss ==
    /\ awaitingReReview
    /\ EnvStep(head, base, feedback,
               /\ dismissals' = dismissals + 1
               /\ awaitingReReview' = FALSE
               /\ UNCHANGED reviews)

Env == EnvPush \/ EnvBaseMove \/ EnvComment \/ EnvReview \/ EnvDismiss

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
(* A pair whose base was never propagated to the head is not reviewable.  *)

(* The parent moved since the last propagation: propagate first.          *)
ReviewParentMoved ==
    /\ phase = "review" /\ Idle /\ pinned = None
    /\ NeedsPropagation
    /\ phase' = "reconcile"
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, pinned, pinnedFeedback,
                   feedbackSnapshot, entry, finalDone, rounds, restarts,
                   passes, active, envEvents>>

ReviewReuse ==
    /\ phase = "review" /\ Idle /\ pinned = None
    /\ ~NeedsPropagation
    /\ reviewedPair = Live
    /\ phase' = "triage"
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, pinned, pinnedFeedback,
                   feedbackSnapshot, entry, finalDone, rounds, restarts,
                   passes, active, envEvents>>

ReviewFreeze ==
    /\ phase = "review" /\ Idle /\ pinned = None
    /\ ~NeedsPropagation
    /\ reviewedPair # Live
    /\ IF rounds < MaxRounds
         THEN /\ BeginMutation("review")
              /\ rounds' = rounds + 1
              /\ UNCHANGED phase
         ELSE /\ phase' = "stopped"
              /\ UNCHANGED <<pinned, rounds, active>>
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, pinnedFeedback,
                   feedbackSnapshot, entry, finalDone, restarts, passes,
                   envEvents>>

(* The review is published against the frozen pair, even if the live PR   *)
(* moved meanwhile. The live pair is then re-checked at once: only an     *)
(* unchanged pair may go on to triage; otherwise reconciliation           *)
(* propagates a parent move or re-reviews a moved head before any triage  *)
(* mutation. pr-review's own COMMENT review never lifts another           *)
(* reviewer's CHANGES_REQUESTED.                                          *)
ReviewPublish ==
    /\ phase = "review"
    /\ EndMutation("review")
    /\ reviewedPair' = pinned
    /\ pinned' = None
    /\ phase' = IF Live = pinned THEN "triage" ELSE "reconcile"
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, pinnedFeedback, feedbackSnapshot, entry,
                   finalDone, rounds, restarts, passes, envEvents>>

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
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, pinned, pinnedFeedback,
                   finalDone, rounds, restarts, passes, active, envEvents>>

(* Prepare a fix against the live pair and the live feedback version.     *)
TriageFixBegin ==
    /\ TriageReady
    /\ BeginMutation("triage")
    /\ pinnedFeedback' = feedback
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, feedbackSnapshot, phase,
                   entry, finalDone, rounds, restarts, passes, envEvents>>

(* Stale prepared actions are rejected before mutation. A moved parent    *)
(* is propagated and re-reviewed; a moved head or new feedback costs a    *)
(* restart. Neither pushes nor records the prepared feedback as handled.  *)
(* A pushed fix still leaves an awaiting_re_review blocker in place, and  *)
(* outside the entry pass the run stops right after the push.             *)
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
    /\ UNCHANGED <<base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, pinnedFeedback, finalDone,
                   rounds, passes, envEvents>>

(* The parent moved before a triage mutation: propagate and re-review.    *)
TriageParentMoved ==
    /\ phase = "triage" /\ Idle
    /\ base # TriageBase
    /\ phase' = "reconcile"
    /\ entry' = FALSE
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, pinned, pinnedFeedback,
                   feedbackSnapshot, finalDone, rounds, restarts, passes,
                   active, envEvents>>

(* Triage stopped only by awaiting_re_review: proceed to review on the    *)
(* initial triage-first pass, stop otherwise. The blocker is preserved,   *)
(* so a later triage cannot complete until a later approval (EnvReview)   *)
(* or a dismissal of the existing review (EnvDismiss) lifts it.           *)
TriageAwaitingReReview ==
    /\ TriageReady
    /\ awaitingReReview
    /\ feedbackSnapshot' = feedback
    /\ phase' = IF entry THEN "review" ELSE "stopped"
    /\ entry' = FALSE
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, pinned, pinnedFeedback,
                   finalDone, rounds, restarts, passes, active, envEvents>>

(* Other actionable feedback remains.                                     *)
TriageBlocked ==
    /\ phase = "triage" /\ Idle
    /\ phase' = "stopped"
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, pinned, pinnedFeedback,
                   feedbackSnapshot, entry, finalDone, rounds, restarts,
                   passes, active, envEvents>>

(* A mandatory capability, such as a pre-mutation base check, is missing. *)
TriageUnsupported ==
    /\ phase = "triage" /\ Idle
    /\ phase' = "unsupported"
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, pinned, pinnedFeedback,
                   feedbackSnapshot, entry, finalDone, rounds, restarts,
                   passes, active, envEvents>>

-----------------------------------------------------------------------------
(* Steps 5-7: reconcile, propagate stack changes, and the final pass.     *)

(* A parent not yet propagated to the head is handled by PropagateBegin.  *)
(* Otherwise a pair other than the reviewed one (a moved head, or a base  *)
(* propagated since the last review) takes precedence: re-review. Only    *)
(* when the reviewed pair is still live does a feedback change alone send *)
(* the PR back to triage.                                                 *)
Reconcile ==
    /\ phase = "reconcile" /\ Idle
    /\ ~NeedsPropagation
    /\ CASE reviewedPair # Live ->
                /\ phase' = "review"
                /\ finalDone' = FALSE
                /\ UNCHANGED restarts
         [] reviewedPair = Live /\ feedback # feedbackSnapshot ->
                /\ IF restarts < MaxRestarts
                     THEN restarts' = restarts + 1 /\ phase' = "triage"
                     ELSE phase' = "stopped" /\ UNCHANGED restarts
                /\ finalDone' = FALSE
         [] OTHER ->
                /\ phase' = IF finalDone THEN "success" ELSE "final"
                /\ UNCHANGED <<finalDone, restarts>>
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, pinned, pinnedFeedback,
                   feedbackSnapshot, entry, rounds, passes, active,
                   envEvents>>

(* The parent moved since the head was last rebased onto it: rebase the   *)
(* head onto the live base, then re-review.                               *)
PropagateBegin ==
    /\ phase = "reconcile"
    /\ NeedsPropagation
    /\ BeginMutation("propagate")
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, pinnedFeedback,
                   feedbackSnapshot, phase, entry, finalDone, rounds,
                   restarts, passes, envEvents>>

(* Never force-push over an unexpected head; stop instead. A successful   *)
(* rebase records the parent it was built on.                             *)
PropagateEnd ==
    /\ phase = "reconcile"
    /\ EndMutation("propagate")
    /\ pinned' = None
    /\ IF Live = pinned
         THEN /\ head' = head + 1
              /\ propagatedBase' = base
              /\ phase' = "review"
         ELSE /\ phase' = "stopped"
              /\ UNCHANGED <<head, propagatedBase>>
    /\ finalDone' = FALSE
    /\ UNCHANGED <<base, feedback, reviews, dismissals, awaitingReReview,
                   reviewedPair, pinnedFeedback, feedbackSnapshot, entry,
                   rounds, restarts, passes, envEvents>>

(* Step 7: refresh feedback and CI with one more triage, then reconcile.  *)
(* The final triage runs only on a stable reviewed pair: if the live pair *)
(* moved after reconciliation chose the final pass, reconcile again.      *)
FinalPass ==
    /\ phase = "final" /\ Idle
    /\ CASE reviewedPair # Live ->
                /\ phase' = "reconcile"
                /\ UNCHANGED <<passes, finalDone>>
         [] reviewedPair = Live /\ passes < MaxPasses ->
                /\ passes' = passes + 1
                /\ finalDone' = TRUE
                /\ phase' = "triage"
         [] OTHER ->
                /\ phase' = "stopped"
                /\ UNCHANGED <<passes, finalDone>>
    /\ UNCHANGED <<head, base, feedback, reviews, dismissals, awaitingReReview,
                   propagatedBase, reviewedPair, pinned, pinnedFeedback,
                   feedbackSnapshot, entry, rounds, restarts, active,
                   envEvents>>

-----------------------------------------------------------------------------

Loop ==
    \/ ReviewParentMoved \/ ReviewReuse \/ ReviewFreeze \/ ReviewPublish
    \/ TriageComplete \/ TriageFixBegin \/ TriageFixEnd \/ TriageParentMoved
    \/ TriageAwaitingReReview \/ TriageBlocked \/ TriageUnsupported
    \/ Reconcile \/ PropagateBegin \/ PropagateEnd \/ FinalPass

Done == phase \in Terminal /\ UNCHANGED vars

Next == Loop \/ Env \/ Done

Spec == Init /\ [][Next]_vars /\ WF_vars(Loop)

-----------------------------------------------------------------------------
(* Checked properties.                                                    *)

(* Final-head/base review: success only with a review of the final pair,  *)
(* built on the live parent, and with the final feedback reconciled by    *)
(* triage.                                                                *)
SuccessReviewedFinalPair ==
    phase = "success" =>
        /\ reviewedPair = Live
        /\ propagatedBase = base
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

(* Only an environment event that changes the approval state lifts        *)
(* awaitingReReview: a newly published review by another reviewer, or     *)
(* another actor's dismissal of the active CHANGES_REQUESTED. No comment  *)
(* and no pr-loop step (pr-review's own COMMENT review included) clears   *)
(* it.                                                                    *)
AwaitingReReviewPreserved ==
    [][awaitingReReview /\ ~awaitingReReview' =>
         /\ envEvents' = envEvents + 1
         /\ \/ reviews' = reviews + 1 /\ feedback' = feedback + 1
            \/ dismissals' = dismissals + 1 /\ feedback' = feedback]_vars

(* Outside the entry pass, a triage fix pushed while awaiting_re_review   *)
(* is active ends the run as stopped at once.                             *)
TriageEnds   == active'["triage"] < active["triage"]
TriagePushes == TriageEnds /\ head' # head
AwaitingPushStops ==
    [][(TriagePushes /\ ~entry /\ awaitingReReview) => phase' = "stopped"]_vars

(* Every review freezes a pair whose base was propagated to the head: a   *)
(* parent that moved after the last propagation is propagated again       *)
(* before it is reviewed.                                                 *)
ReviewOnPropagatedBase ==
    [][active'["review"] > active["review"] => pinned'[1] = propagatedBase]_vars

(* Entering triage from review, reconciliation, or the final pass         *)
(* requires the verified review to match the live pair: a just-published  *)
(* or reused review must still be current, reconciliation sends only a    *)
(* feedback-only change back to triage, and the final triage runs only on *)
(* the stable reviewed pair.                                              *)
TriageResumesOnReviewedPair ==
    [][(phase \in {"review", "reconcile", "final"} /\ phase' = "triage")
         => (reviewedPair' = Live')]_vars

(* A triage fix is pushed only when it was prepared against the live      *)
(* head, the verified parent, and the live feedback; otherwise neither    *)
(* the head nor the handled feedback version changes.                     *)
TriagePushesOnlyFreshFix ==
    [][TriageEnds =>
        IF head' # head
          THEN /\ pinned = Live
               /\ base = TriageBase
               /\ feedback = pinnedFeedback
               /\ feedbackSnapshot' = feedback
          ELSE feedbackSnapshot' = feedbackSnapshot]_vars

=============================================================================

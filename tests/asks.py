"""The fields an open ask addressed to Jan must carry for the board to accept it."""

ASK_CONTEXT = {"context": "what this is, why it is needed and what the answer unblocks"}
ASK = {**ASK_CONTEXT, "options": [{"label": "go ahead", "then": "the work carries on"}]}

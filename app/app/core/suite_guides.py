"""Workflow copy shared by the four product guides."""

FOOTER = (
    ("Home", "https://notepreso.com/"),
    ("Pricing", "https://notepreso.com/pricing"),
    ("Help", "https://notepreso.com/support"),
    ("Guide", "/how-to"),
    ("Terms", "https://notepreso.com/terms"),
    ("Privacy", "https://notepreso.com/privacy"),
    ("Refund Policy", "https://notepreso.com/refund-policy"),
)

GUIDES = {
    "notes": {
        "title": "Speaker Notes guide",
        "description": "Add speaker notes to a PowerPoint and prepare for audience questions.",
        "workspace": "/app",
        "sections": [
            ("Speaker Notes", [
                "Open Speaker Notes and choose your PowerPoint. The upload field starts empty. You select the file for each new job.",
                "Choose the language, audience and note length. In Advanced settings, choose whether to fill empty notes, append to existing notes, or replace them.",
                "Select Process PowerPoint to check the slide count and estimated credits. Review the estimate, then start processing.",
                "Open the completed job to review notes, or download the editable PowerPoint. Refreshing during processing reconnects to the same job.",
            ]),
            ("Q&A Prep", [
                "Switch to Q&A Prep or open it from a saved job in Recent jobs. You can also start with a PPTX without generating notes first.",
                "Choose the audience, number of questions and answer language. Add a short focus if you want the questions to cover a particular topic.",
                "Select Generate Q&A. Review the suggested answers and any supporting slide references before presenting.",
            ]),
        ],
    },
    "presentation": {
        "title": "Presentation guide",
        "description": "Create, review and revise an editable PowerPoint in Presentation.",
        "workspace": "/app",
        "sections": [
            ("Create a presentation", [
                "In Projects, start from a brief, a document, or paste your slide content. Add a project name and describe the audience and goal.",
                "Choose how the tool should use your source. Review the advanced options and the AI Credit estimate shown for your generation.",
                "Generate the presentation. Review the result and export the editable PowerPoint. Reopen the project to check a running job or its saved result.",
            ]),
            ("Journal to PPT", [
                "Choose Journal to PPT from Workspace and upload a research PDF. Select the source handling option that fits your deck.",
                "Review the generated slides and download the PowerPoint. Use Q&A Prep from the result to prepare for audience questions.",
            ]),
            ("Update PowerPoint", [
                "Choose Update a PowerPoint beside Start from scratch. You can also open it from a completed export.",
                "Choose a PPTX up to 50 MB and describe the new slides. You can attach up to five references totaling 50 MB and choose the output language.",
                "Luna, Terra, and Sol use 1, 3, and 6 AI Credits per added slide, respectively. You can let the model request illustrations for new slides.",
                "Use Review changes to preview the new slides, then download the full editable PPTX. Find processing, failed, and ready jobs under Recent PowerPoint updates in Projects.",
            ]),
        ],
    },
    "translation": {
        "title": "PowerPoint Translator guide",
        "description": "Translate slide text and speaker notes using your NotePreso account.",
        "workspace": "/",
        "sections": [
            ("Translate a PowerPoint", [
                "Open Translator with your NotePreso Pro account. It uses the same subscription and AI Credit balance as Speaker Notes and Presentation.",
                "Choose a PowerPoint, set the original language or use automatic detection, then choose the translation language.",
                "Review the text-fit option and the credit estimate, then start translation. Refreshing reconnects to the saved job.",
                "Download the translated PPTX. Open the report to check segments that need review and any text that may need layout adjustments.",
            ]),
        ],
    },
    "fixer": {
        "title": "PPT Fixer guide",
        "description": "Improve slides in their existing design, format text, or recover an unreadable PowerPoint.",
        "workspace": "/",
        "sections": [
            ("Improve your slides with AI", [
                "Upload a PPTX. Enter a slide range or leave it blank to improve the whole deck. Use Additional instruction to ask for clearer wording, specific title formatting, or tables for existing comparisons.",
                "Luna, Terra, and Sol use 1, 3, and 6 AI Credits per selected slide, respectively. The AI preserves the slide template and works inside existing layouts.",
            ]),
            ("Format or recover a file", [
                "Apply text formatting changes fonts and point sizes without AI Credits.",
                "Recover an unreadable file tries to reopen a PPT or PPTX and saves a fresh PPTX. Recovery depends on which file parts are readable. Review the result for conversion differences.",
            ]),
            ("Review and download", [
                "Compare available before-and-after slide previews and download the full editable PPTX. Open it in PowerPoint to play animations.",
                "Refreshing reconnects to the same job. Recent Fixer jobs keeps processing, completed, and failed jobs for up to seven days. Download results you want to keep.",
            ]),
        ],
    },
}

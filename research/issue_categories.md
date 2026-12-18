
# GitHub Issue Categories and Classification Rules

## 1. Overview

This document defines the categories, priority levels, severity levels, and classification rules used by the AI-powered GitHub Issue Auto-Triage system.

The objective is to classify incoming GitHub issues consistently and help maintainers identify issues requiring attention.

## 2. Issue Categories

The system supports four primary issue categories.

### 2.1 Bug (`bug`)
An issue describing unexpected behaviour, errors, crashes, or functionality that does not work as intended.

Examples:
- Application crashes during login.
- API returns an unexpected error.
- Data is not saved correctly.
- A function produces incorrect output.

### 2.2 Feature Request (`feature`)
An issue requesting new functionality or improvements to existing features.

Examples:
- Add dark mode support.
- Introduce user profile customization.
- Add support for another database.
- Improve search functionality.

### 2.3 Documentation (`docs`)
An issue concerning missing, incorrect, outdated, or unclear project documentation.

Examples:
- Installation instructions are outdated.
- An API endpoint is not documented.
- A tutorial contains incorrect information.
- Configuration instructions are unclear.

### 2.4 Question (`question`)
An issue asking for clarification, guidance, or assistance regarding the project.

Examples:
- How do I configure the application?
- Is a particular feature supported?
- How can I use a specific API?
- Why does a particular configuration option exist?

### 2.5 Insufficient evidence (`unknown`)

Use this fallback when the report does not support any primary category.
Decide each field independently. A vague report without actionable context
gets confidence below 0.5 and no unsupported labels.

## 3. Priority Levels

Priority represents how urgently an issue should be addressed.

| Priority | Description |
|---|---|
| Critical | Requires immediate attention due to severe operational impact. |
| High | Should be addressed as soon as reasonably possible. |
| Medium | Should be addressed during normal development. |
| Low | Can be postponed without significant impact. |
| Unknown | Insufficient evidence of urgency. |

## 4. Severity Levels

Severity represents the impact of an issue on application functionality and users.

| Severity | Description |
|---|---|
| Critical | System-wide failure, major data loss, or credible exposure of private data. |
| Major | Breaks important functionality or significantly affects users. |
| Minor | Affects limited functionality with available workarounds. |
| Trivial | Causes negligible functional impact or minor inconvenience. |
| Not applicable (`not_applicable`) | Feature or question without an existing defect. |
| Unknown (`unknown`) | Insufficient evidence of impact. |

For documentation, assess the consequence of following the instructions.
Blocked installation or recovery is major, missing details with a workaround
are minor, and cosmetic mistakes are trivial. A credible cross-account data
exposure report warrants critical severity even if its scope remains uncertain.
Explain the uncertainty. Critical priority requires immediate intervention.

## 5. Classification Rules

1. Classification must consider both the issue title and body.
2. Available comments may be considered as additional context.
3. Classification must be based on the issue's actual meaning.
4. Requests for new functionality must be classified as features.
5. Unexpected application behaviour must be classified as bugs.
6. Missing or incorrect instructions must be classified as documentation issues.
7. Requests for clarification or assistance must be classified as questions.
8. Missing information must not be treated as confirmed evidence.
9. Ambiguous issues should receive lower confidence and an explanatory reason.
10. Priority and severity must be evaluated independently.

## 6. Priority and Severity Distinction

Priority and severity are separate classification attributes.

- Severity measures how seriously the issue affects the application.
- Priority measures how urgently the issue should be addressed.

An issue can have high severity but low priority depending on how frequently it occurs, how many users are affected, and whether a workaround exists.

## 7. Classification Output Expectations

Each classified issue should contain:

- Category
- Priority
- Severity
- Suggested labels
- Confidence score
- Classification reason

The classification reason should briefly explain why the issue received its category, priority, and severity.

## 8. Handling Ambiguous Issues

When an issue does not provide sufficient information:

- Avoid making unsupported assumptions.
- Use the available information.
- Lower the confidence score when appropriate.
- Explain what information is missing.
- Recommend manual maintainer review when necessary.

## 9. Objective

The classification system should produce consistent, explainable, and useful results while allowing maintainers to review and approve AI-generated suggestions.

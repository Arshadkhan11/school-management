"""Demo logins. The password is shared. Usernames are unique only inside one school."""

DEMO_PASSWORD = "Demo-school-2026"

# The same admin username exists in both schools. The host decides which login it is.
DEMO_LOGINS = (
    ("Sunrise admin", "sunrise.localhost", "A184220"),
    ("Sunrise coordinator", "sunrise.localhost", "C552001"),
    ("Sunrise teacher", "sunrise.localhost", "T184220"),
    ("Sunrise parent", "sunrise.localhost", "P184220"),
    ("Lakeview admin", "lakeview.localhost", "A184220"),
    ("Platform superuser", "admin.localhost", "super"),
    ("Platform support", "admin.localhost", "support"),
)

SECOND_PARENT_EMAIL = "rahul.gupta@sampleschool.edu.in"

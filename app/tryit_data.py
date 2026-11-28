"""Things to try (app/tryit.py): plain-English examples a visitor can type, spread over all the data FURP holds.
(category, question). Each is checked by running it (app/tryit.py check) and only shown while it returns something."""

EXAMPLES = [
    # companies: profiles, rivals, risks (SEC filings)
    ("companies", "Tell me about Walmart"),
    ("companies", "Who are the competitors of Nike?"),
    ("companies", "What are Tesla's biggest risks?"),
    ("companies", "Coca-Cola vs Pepsi"),
    ("companies", "Companies similar to Starbucks"),
    ("companies", "Tell me about Netflix"),
    ("companies", "Kroger vs Albertsons"),
    ("companies", "What are the risks at Boeing?"),
    ("companies", "Who competes with Home Depot?"),
    ("companies", "Tell me about Costco"),
    # nonprofits and galas
    ("nonprofits", "What charities spend the most on galas and parties?"),
    ("nonprofits", "Tell me about the Gates Foundation"),
    ("nonprofits", "Which food banks have the most revenue?"),
    ("nonprofits", "Which foundations give the most to universities?"),
    ("nonprofits", "Tell me about the American Red Cross"),
    ("nonprofits", "Who are the highest paid nonprofit CEOs?"),
    ("nonprofits", "Which charities spend the most on fundraising?"),
    ("nonprofits", "Who funds Planned Parenthood?"),
    ("nonprofits", "Which hospitals pay executives over a million dollars?"),
    # political money
    ("politics", "List large donors to politicians and the funds or firms they're tied to"),
    ("politics", "Who are the biggest political donors in Texas?"),
    ("politics", "Which companies have PACs that give the most?"),
    ("politics", "Which political committees raise the most money?"),
    ("politics", "Which billionaires give the most to politicians?"),
    # lobbying and foreign agents
    ("lobbying", "Which companies spend the most on lobbying?"),
    ("lobbying", "Who lobbies for Amazon?"),
    ("lobbying", "Which nonprofits spend the most on lobbying?"),
    ("lobbying", "Who are the registered foreign agents for China?"),
    ("lobbying", "Which law firms earn the most from lobbying?"),
    # federal money
    ("federal", "Which companies get the most federal contracts?"),
    ("federal", "How much federal money does Lockheed Martin get?"),
    ("federal", "Which universities get the most federal awards?"),
    ("federal", "Which nonprofits get the most federal grants?"),
    # funds, advisers, deals
    ("funds", "Which hedge funds manage the most money?"),
    ("funds", "Tell me about BlackRock"),
    ("funds", "Which venture funds raised the most this year?"),
    ("funds", "Which investment advisers manage the most private funds?"),
    ("funds", "Which companies recently filed to go public?"),
    ("funds", "Which underwriters lead the most IPOs?"),
    ("funds", "Which companies buy back the most of their own stock?"),
    ("funds", "Which donor-advised fund sponsors give out the least?"),
    # food and recalls
    ("food", "Which companies have the most food recalls?"),
    ("food", "Show recent meat and poultry recalls"),
    ("food", "Food recalls at Tyson Foods"),
    ("food", "Which food companies get federal contracts and recalls?"),
    # schools and colleges
    ("schools", "Highest paid college football coaches"),
    ("schools", "Which university presidents are paid the most?"),
    ("schools", "Which colleges have the worst student loan default rates?"),
    ("schools", "How much does Ohio State pay its coaches?"),
    ("schools", "Which universities hold the most patents?"),
    # pay and people
    ("pay", "Who are the highest paid nonprofit executives in Ohio?"),
    ("pay", "Top paid people at Stanford University"),
    ("pay", "Highest paid state employees in Texas"),
    ("pay", "Which nonprofit employees earn over a million dollars?"),
    # health
    ("health", "Which drug companies pay doctors the most?"),
    ("health", "Which hospitals have the biggest budgets?"),
    ("health", "Which companies sponsor the biggest 401(k) plans?"),
    # places and economy
    ("places", "Which counties have the poorest residents and the richest nonprofits?"),
    ("places", "Median income in Cook County, Illinois"),
    ("places", "How is the economy doing?"),
    ("places", "Which cities have the most nonprofits per resident?"),
    # international
    ("international", "Largest charities in the UK"),
    ("international", "Which UK charities get money from US foundations?"),
    ("international", "Biggest UK companies"),
    # patents and trademarks
    ("ip", "Who owns the most trademarks?"),
    ("ip", "Which companies hold the most patents?"),
    # news and events
    ("news", "In the news: Boeing"),
    ("news", "Recent news about Tesla"),
    # misc
    ("pensions", "Which pension funds invest the most in private equity?"),
    ("pay", "Highest paid coaches at nonprofit universities"),
    ("companies", "What does Apple say about its competition?"),
    ("companies", "What are Amazon's biggest risks?"),
    ("nonprofits", "Which animal charities have the most revenue?"),
    ("nonprofits", "Biggest foundations in California"),
    ("politics", "Which members of Congress take the most from lobbyists?"),
    ("lobbying", "Who lobbies for Pfizer?"),
    ("federal", "How much federal money does Boeing get?"),
    ("funds", "Tell me about Vanguard"),
]

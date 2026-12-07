import os
import jinja2

class EmailWriter():
  def __init__(self):
    self.template_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "text")

  def _env(self):
    return jinja2.Environment(loader=jinja2.FileSystemLoader(self.template_path))

  def Render(self, template_name, context):
    return self._env().get_template(template_name).render(context)

  def RenderString(self, source, context):
    """Render a template given as a string (templates it includes are still loaded from text/)."""
    return self._env().from_string(source).render(context)

  def Write(self, template_name, content):
    return self.Render(template_name, { 'content' : content })

